"""Exercise logging without encoding media or touching real input files.

Run with: python3 -m unittest discover -s tests
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "compress_mkv.sh"
MOCK_TOOL = r'''
import json
import os
from pathlib import Path
import shutil
import sys

name = Path(sys.argv[0]).name
args = sys.argv[1:]
if name == "ffprobe":
    query = args[args.index("-show_entries") + 1]
    source = Path(args[-1]).stem
    values = {
        "stream=width,height": "1920x1080",
        "stream=color_transfer": "bt709",
        "stream=color_primaries": "bt709",
        "stream=field_order": "progressive",
        "format_tags=COMPRESSED_BY": "compress_mkv" if source == "tagged" else "",
        "stream=bit_rate": "1000000" if source == "low" else "50000000",
        "stream_tags=language": "eng",
    }
    value = values[query.split(":")[0]]
    if query.startswith("stream=color_"):
        variable = "SOURCE_TRANSFER" if "color_transfer" in query else "SOURCE_PRIMARIES"
        value = os.environ.get(variable, value)
    elif query.startswith("stream=field_order"):
        value = os.environ.get("SOURCE_FIELD_ORDER", value)
    if query.startswith(("stream=color_", "stream=field_order")):
        if os.environ.get("SOURCE_SIDE_DATA") and ":stream_side_data=" not in query:
            value += "x"
    print(value)
elif name == "mktemp":
    Path("mktemp-args.json").write_text(json.dumps(args))
    output = Path.cwd() / "encoding-temp.mkv"
    output.touch()
    print(output)
elif name == "ffmpeg":
    Path("encoder-args.json").write_text(json.dumps(args))
    print("NOISY_FFMPEG_PROGRESS", file=sys.stderr)
    if os.environ.get("FAIL_ENCODER"):
        sys.exit(7)
    Path(args[-1]).write_bytes(b"x" * int(os.environ.get("OUTPUT_SIZE", "500")))
elif name == "rsync":
    print("NOISY_RSYNC_PROGRESS")
    if os.environ.get("FAIL_COPY"):
        sys.exit(8)
    shutil.copyfile(args[-2], args[-1])
'''


class CompressionLoggingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        tools = self.root / "bin"
        tools.mkdir()
        for tool in ("ffprobe", "ffmpeg", "rsync", "mktemp"):
            executable = tools / tool
            executable.write_text(f"#!{sys.executable}\n" + MOCK_TOOL)
            executable.chmod(0o755)
        self.env = {**os.environ, "PATH": f"{tools}:{os.defpath}"}

    def media(self, name):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 1000)
        return path

    def run_script(self, path, *args, response="y\n", **env):
        return subprocess.run(
            ["bash", str(SCRIPT), str(path), *args],
            cwd=self.root,
            env={**self.env, **env},
            input=response,
            capture_output=True,
            text=True,
        )

    def log(self):
        return (self.root / "compress_mkv.log").read_text()

    def test_success_and_append_without_progress_noise(self):
        source = self.media("movie.mkv")
        for _ in range(2):
            result = self.run_script(source)
            self.assertEqual(result.returncode, 0, result.stderr)
        log = self.log()
        self.assertEqual(log.count("Run started:"), 2)
        self.assertEqual(log.count("Run complete:"), 2)
        self.assertIn(f"Compressing {source}", log)
        self.assertIn(f"Compressed {source}", log)
        self.assertIn("compressed=1, skipped=0, discarded=0", log)
        self.assertIn("saved 500, 50%", log)
        self.assertIn("NOISY_FFMPEG_PROGRESS", result.stderr)
        self.assertIn("NOISY_RSYNC_PROGRESS", result.stdout)
        self.assertNotIn("NOISY", log)
        self.assertRegex(log.splitlines()[0], r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{4}\]")

    def test_batch_skip_reasons_and_counts(self):
        batch = self.root / "batch"
        self.media("batch/tagged.mkv")
        self.media("batch/low.mkv")
        skipped = self.media("batch/listed.mkv")
        (self.root / "compress_mkv_skip.txt").write_text(f"{skipped}\n")
        result = self.run_script(batch)
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.log()
        self.assertIn("Found 3 MKV file(s) to inspect", log)
        self.assertIn("already compressed", log)
        self.assertIn("source bitrate", log)
        self.assertIn("in " + str(self.root / "compress_mkv_skip.txt"), log)
        self.assertIn("processed=3/3, compressed=0, skipped=3, discarded=0", log)
        self.assertNotIn("Compressing ", log)

    def test_nocompress_single_file(self):
        source = self.media("movie.mkv")
        (self.root / "nocompress").touch()
        result = self.run_script(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nocompress marker found", self.log())
        self.assertIn("compressed=0, skipped=1, discarded=0", self.log())

    def test_discard_preserves_original(self):
        source = self.media("movie.mkv")
        result = self.run_script(source, OUTPUT_SIZE="900")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Insufficient reduction for " + str(source), self.log())
        self.assertIn("Added to skip list:", self.log())
        self.assertIn("compressed=0, skipped=0, discarded=1", self.log())
        self.assertEqual(source.stat().st_size, 1000)
        self.assertFalse((self.root / "movie_compressed.mkv").exists())

    def test_failures_do_not_log_success(self):
        source = self.media("movie.mkv")
        for variable, status in (("FAIL_ENCODER", 7), ("FAIL_COPY", 8)):
            with self.subTest(variable=variable):
                result = self.run_script(source, **{variable: "1"})
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertIn(f"ERROR: Run failed (exit {status}), input: {source}", self.log())
                self.assertNotIn("Run complete:", self.log())
                self.assertNotIn("Compressed ", self.log())

    def test_cancellation(self):
        self.media("batch/one.mkv")
        self.media("batch/two.mkv")
        result = self.run_script(self.root / "batch", response="n\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Run cancelled before compression", self.log())
        self.assertNotIn("Compressing ", self.log())

    def test_hdr_detection_with_dolby_vision_side_data(self):
        source = self.media("dolby-vision.mkv")
        result = self.run_script(
            source, SOURCE_TRANSFER="smpte2084", SOURCE_PRIMARIES="bt2020", SOURCE_SIDE_DATA="1"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Mode: HDR10 output", self.log())
        self.assertNotIn("Mode: SDR output", self.log())
        args = json.loads((self.root / "encoder-args.json").read_text())
        self.assertEqual(args[args.index("-color_trc") + 1], "smpte2084")
        self.assertEqual(args[args.index("-pix_fmt") + 1], "yuv420p10le")

    def test_hdr_transfer_and_primaries_detection(self):
        source = self.media("movie.mkv")
        cases = (
            ("smpte2084", "unknown", True),
            ("arib-std-b67", "bt2020", True),
            ("unknown", "bt2020", True),
            ("bt709", "bt2020", True),
            ("bt709", "bt709", False),
            ("unknown", "unknown", False),
        )
        for transfer, primaries, hdr in cases:
            with self.subTest(transfer=transfer, primaries=primaries):
                result = self.run_script(source, SOURCE_TRANSFER=transfer, SOURCE_PRIMARIES=primaries, SOURCE_SIDE_DATA="1")
                self.assertEqual(result.returncode, 0, result.stderr)
                expected = "Mode: HDR10 output" if hdr else "Mode: SDR output"
                self.assertIn(expected, result.stdout)

    def test_sdr_flag_still_tone_maps_detected_hdr(self):
        source = self.media("hdr.mkv")
        result = self.run_script(source, "--sdr", SOURCE_TRANSFER="smpte2084", SOURCE_PRIMARIES="bt2020", SOURCE_SIDE_DATA="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Mode: SDR output (HDR→SDR tone mapping)", self.log())
        args = json.loads((self.root / "encoder-args.json").read_text())
        self.assertIn("tonemap=", args[args.index("-vf") + 1])
        self.assertEqual(args[args.index("-color_trc") + 1], "bt709")

    def test_gpu_also_uses_fixed_hdr_detection(self):
        source = self.media("hdr.mkv")
        result = self.run_script(source, "--gpu", SOURCE_TRANSFER="smpte2084", SOURCE_PRIMARIES="bt2020", SOURCE_SIDE_DATA="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Mode: HDR10 output", self.log())
        args = json.loads((self.root / "encoder-args.json").read_text())
        self.assertEqual(args[args.index("-c:v") + 1], "hevc_vaapi")
        self.assertEqual(args[args.index("-vf") + 1], "format=p010,hwupload")

    def test_interlaced_field_orders_with_and_without_side_data(self):
        source = self.media("interlaced.mkv")
        for field_order in ("tt", "bb", "tb", "bt"):
            for side_data in ("", "1"):
                with self.subTest(field_order=field_order, side_data=side_data):
                    result = self.run_script(
                        source, SOURCE_FIELD_ORDER=field_order, SOURCE_SIDE_DATA=side_data
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("Interlaced input detected, will deinterlace", result.stdout)
                    args = json.loads((self.root / "encoder-args.json").read_text())
                    self.assertEqual(args[args.index("-vf") + 1], "yadif")

    def test_interlaced_filter_order_for_hdr_gpu_and_tone_mapping(self):
        source = self.media("interlaced.mkv")
        cases = (
            ((), "smpte2084", "bt2020", "yadif"),
            (("--gpu",), "bt709", "bt709", "yadif,format=nv12,hwupload"),
            (("--gpu",), "smpte2084", "bt2020", "yadif,format=p010,hwupload"),
            (("--sdr",), "smpte2084", "bt2020", None),
            (("--sdr", "--gpu"), "smpte2084", "bt2020", None),
        )
        for flags, transfer, primaries, expected_filter in cases:
            with self.subTest(flags=flags, transfer=transfer):
                result = self.run_script(
                    source, *flags, SOURCE_FIELD_ORDER="tt", SOURCE_SIDE_DATA="1",
                    SOURCE_TRANSFER=transfer, SOURCE_PRIMARIES=primaries,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                args = json.loads((self.root / "encoder-args.json").read_text())
                self.assertIn("-vf", args)
                video_filter = args[args.index("-vf") + 1]
                if expected_filter is not None:
                    self.assertEqual(video_filter, expected_filter)
                else:
                    self.assertTrue(video_filter.startswith("yadif,zscale="), video_filter)
                    self.assertIn("tonemap=", video_filter)
                    expected_end = "format=nv12,hwupload" if "--gpu" in flags else "format=yuv420p"
                    self.assertTrue(video_filter.endswith(expected_end), video_filter)

    def test_progressive_and_unknown_field_orders_are_not_deinterlaced(self):
        source = self.media("progressive.mkv")
        for field_order in ("progressive", "unknown", ""):
            for side_data in ("", "1"):
                with self.subTest(field_order=field_order, side_data=side_data):
                    result = self.run_script(
                        source, SOURCE_FIELD_ORDER=field_order, SOURCE_SIDE_DATA=side_data
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("Interlaced input detected", result.stdout)
                    args = json.loads((self.root / "encoder-args.json").read_text())
                    self.assertNotIn("-vf", args)

    def test_default_tmp_dir_is_unchanged(self):
        source = self.media("movie.mkv")
        result = self.run_script(source)
        self.assertEqual(result.returncode, 0, result.stderr)
        args = json.loads((self.root / "mktemp-args.json").read_text())
        self.assertEqual(Path(args[0]).parent, Path("/tmp").resolve())
        self.assertEqual(Path(args[0]).name, "compress_mkv_XXXXXX.mkv")

    def test_tmp_dir_override_supports_spaces_and_relative_paths(self):
        source = self.media("movie.mkv")
        scratch = self.root / "encoding scratch"
        scratch.mkdir()
        cases = (
            ((f"--tmp-dir={scratch}",), scratch),
            (("--tmp-dir", str(scratch)), scratch),
            (("--tmp-dir=encoding scratch",), scratch),
            (("--tmp-dir=.",), self.root),
        )
        for flags, expected_directory in cases:
            with self.subTest(flags=flags):
                result = self.run_script(source, *flags)
                self.assertEqual(result.returncode, 0, result.stderr)
                args = json.loads((self.root / "mktemp-args.json").read_text())
                self.assertEqual(Path(args[0]).parent, expected_directory.resolve())
                self.assertEqual(Path(args[0]).name, "compress_mkv_XXXXXX.mkv")
                self.assertIn(f"tmp_dir={expected_directory.resolve()}", result.stdout)

    def test_invalid_tmp_dir_fails_before_encoding(self):
        source = self.media("movie.mkv")
        cases = (
            ((f"--tmp-dir={self.root / 'missing'}",), "Temporary directory"),
            ((f"--tmp-dir={source}",), "Temporary directory"),
            (("--tmp-dir=",), "Temporary directory"),
            (("--tmp-dir",), "requires a directory"),
            (("--tmp-dir", "--gpu"), "requires a directory"),
        )
        for flags, message in cases:
            with self.subTest(flags=flags):
                result = self.run_script(source, *flags)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertFalse((self.root / "encoder-args.json").exists())
                self.assertFalse((self.root / "mktemp-args.json").exists())
                self.assertEqual(source.stat().st_size, 1000)

    def test_overwrite(self):
        source = self.media("movie.mkv")
        result = self.run_script(source, "--overwrite")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(source.stat().st_size, 500)
        self.assertIn("overwrite=true", self.log())
        self.assertIn("compressed=1, skipped=0, discarded=0", self.log())


if __name__ == "__main__":
    unittest.main()
