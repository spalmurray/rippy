"""Color-tag audit tests; no real media is modified or encoded."""

import contextlib
import copy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audit_hdr


def metadata(transfer="bt709", primaries="bt709", **overrides):
    stream = {
        "color_transfer": transfer,
        "color_primaries": primaries,
        "color_space": "bt2020nc" if primaries == "bt2020" else "bt709",
        "color_range": "tv",
        "pix_fmt": "yuv420p10le" if primaries == "bt2020" else "yuv420p",
        **overrides,
    }
    return {"streams": [stream], "frames": [{}], "format": {"tags": {}}}


class MetadataAuditTests(unittest.TestCase):
    def test_sdr_and_ten_bit_sdr_are_not_hdr(self):
        for pix_fmt in ("yuv420p", "yuv420p10le"):
            result = audit_hdr.inspect_metadata(metadata(pix_fmt=pix_fmt))
            self.assertEqual(result["signal"], "SDR tags")
            self.assertFalse(result["detected_hdr"])
            self.assertEqual(result["warnings"], [])

    def test_pq_and_dolby_vision_stream_and_frame_side_data(self):
        data = metadata("smpte2084", "bt2020", side_data_list=[
            {"side_data_type": "DOVI configuration record", "dv_profile": 7},
        ])
        data["frames"][0]["side_data_list"] = [
            {"side_data_type": "Mastering display metadata"},
            {"side_data_type": "Content light level metadata"},
            {"side_data_type": "Dolby Vision Metadata"},
        ]
        result = audit_hdr.inspect_metadata(data)
        self.assertTrue(result["detected_hdr"])
        self.assertEqual(result["signal"], "PQ")
        self.assertEqual(len(result["side_data_types"]), 4)
        self.assertIn("Dolby Vision metadata is not explicitly preserved by compressor", result["warnings"])
        self.assertIn("Mastering/CLL metadata is not explicitly preserved by compressor", result["warnings"])

    def test_missing_tags_with_frame_only_hdr_evidence(self):
        data = metadata(None, None)
        data["frames"][0] = {"color_transfer": "smpte2084", "side_data_list": [
            {"side_data_type": "HDR Dynamic Metadata SMPTE2094-40 (HDR10+)"},
        ]}
        result = audit_hdr.inspect_metadata(data)
        self.assertFalse(result["detected_hdr"])
        self.assertIn("HDR evidence missed by compressor's stream-tag detector", result["warnings"])
        self.assertIn("Missing/unknown color_transfer", result["warnings"])
        self.assertIn("HDR10+ metadata is not explicitly preserved by compressor", result["warnings"])
        self.assertTrue(any("Stream/frame mismatch" in warning for warning in result["warnings"]))

    def test_hlg_and_ambiguous_bt2020_are_flagged(self):
        result = audit_hdr.inspect_metadata(metadata("arib-std-b67", "bt2020"))
        self.assertEqual(result["signal"], "HLG")
        self.assertIn("HLG would be relabeled PQ by compressor without transfer conversion", result["warnings"])
        result = audit_hdr.inspect_metadata(metadata("unknown", "bt2020"))
        self.assertTrue(result["detected_hdr"])
        self.assertEqual(result["signal"], "BT.2020 (ambiguous)")
        self.assertIn("BT.2020 alone does not prove HDR; compressor assumes PQ", result["warnings"])

    def test_unsupported_dolby_profile_and_eight_bit_hdr(self):
        data = metadata("smpte2084", "bt2020", pix_fmt="yuv420p", side_data_list=[
            {"side_data_type": "DOVI configuration record", "dv_profile": 5},
        ])
        result = audit_hdr.inspect_metadata(data)
        self.assertTrue(any("profile 5" in warning for warning in result["warnings"]))
        self.assertTrue(any("8-bit" in warning for warning in result["warnings"]))

    def test_unknown_transfer_and_no_first_frame_are_visible(self):
        data = metadata("future-hdr")
        data["frames"] = []
        result = audit_hdr.inspect_metadata(data)
        self.assertEqual(result["signal"], "unknown")
        self.assertIn("Unclassified transfer: future-hdr", result["warnings"])
        self.assertIn("First frame unavailable; frame-only HDR metadata not checked", result["warnings"])

    def test_previously_compressed_tag_is_reported_without_mutating_input(self):
        data = metadata()
        data["format"]["tags"]["COMPRESSED_BY"] = "compress_mkv"
        before = copy.deepcopy(data)
        result = audit_hdr.inspect_metadata(data)
        self.assertTrue(result["compressed_by_script"])
        self.assertEqual(data, before)

    def test_missing_video_stream_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "No primary video"):
            audit_hdr.inspect_metadata({"streams": []})


class AuditScriptTests(unittest.TestCase):
    @patch("audit_hdr.subprocess.run")
    def test_probe_reads_json_with_stream_and_first_frame_metadata(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps(metadata()), "")
        result = audit_hdr.probe_movie(Path("a movie [id].mkv"))
        command = run.call_args.args[0]
        self.assertEqual(command[-1], "a movie [id].mkv")
        self.assertEqual(command[command.index("-of") + 1], "json")
        self.assertEqual(command[command.index("-read_intervals") + 1], "%+#1")
        self.assertIn("-show_frames", command)
        self.assertEqual(result["signal"], "SDR tags")

    @patch("audit_hdr.subprocess.run")
    def test_recursive_scan_includes_uppercase_and_nocompress_and_continues_errors(self, run):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "nocompress").touch()
            for name in ("a.MKV", "b.mp4", "bad.mkv", "poster.jpg"):
                (root / name).write_bytes(b"untouched")
            nested = root / "nested"
            nested.mkdir()
            (nested / "movie.mkv").write_bytes(b"untouched")

            def probe(command, **kwargs):
                if Path(command[-1]).name == "bad.mkv":
                    raise subprocess.CalledProcessError(1, command, stderr="Invalid media")
                return subprocess.CompletedProcess(command, 0, json.dumps(metadata()), "")

            run.side_effect = probe
            report = audit_hdr.audit_directory(root)
            summary = audit_hdr.summarize(report)
            self.assertEqual(summary["files"], 4)
            self.assertEqual(summary["probe_failures"], 1)
            self.assertEqual(summary["inventory"]["color_transfer"], {"bt709": 3})
            for path in root.rglob("*"):
                if path.is_file() and path.name != "nocompress":
                    self.assertEqual(path.read_bytes(), b"untouched")

    @patch("audit_hdr.shutil.which", return_value="/usr/bin/ffprobe")
    @patch("audit_hdr.audit_directory")
    def test_json_output_and_empty_directory_status(self, scan, which):
        with tempfile.TemporaryDirectory() as directory:
            scan.return_value = {"directory": directory, "files": [], "scan_errors": []}
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                status = audit_hdr.main([directory, "--json"])
            report = json.loads(output.getvalue())
            self.assertEqual(status, 1)
            self.assertEqual(report["summary"]["files"], 0)


if __name__ == "__main__":
    unittest.main()
