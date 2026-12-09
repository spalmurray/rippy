#!/usr/bin/env python3
"""Read-only inventory of movie color tags and HDR metadata using ffprobe."""

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".mov", ".avi", ".ts", ".m2ts", ".webm", ".mpg", ".mpeg", ".wmv", ".vob"}
COLOR_FIELDS = ("color_transfer", "color_primaries", "color_space", "color_range")
INVENTORY_FIELDS = (*COLOR_FIELDS, "pix_fmt", "field_order")
MISSING = {None, "", "unknown", "unspecified", "reserved", "N/A"}
HDR_TRANSFERS = {"smpte2084": "PQ", "arib-std-b67": "HLG"}
SDR_TRANSFERS = {"bt709", "gamma22", "gamma28", "smpte170m", "smpte240m", "iec61966-2-1", "iec61966-2-4", "bt1361e", "bt2020-10", "bt2020-12"}
EIGHT_BIT_FORMATS = {"yuv420p", "yuv422p", "yuv444p", "yuvj420p", "yuvj422p", "yuvj444p", "nv12", "nv21", "rgb24", "bgr24", "gbrp"}


def inspect_metadata(metadata):
    streams = metadata.get("streams", [])
    if not streams:
        raise ValueError("No primary video stream found")
    stream = streams[0]
    frames = metadata.get("frames", [])
    frame = frames[0] if frames else {}
    side_data = stream.get("side_data_list", []) + frame.get("side_data_list", [])
    side_types = sorted({entry.get("side_data_type", "unknown") for entry in side_data})
    side_names = " ".join(side_types).lower()
    dolby_vision = "dovi" in side_names or "dolby vision" in side_names
    hdr10_plus = "2094-40" in side_names or "hdr10+" in side_names
    static_hdr = "mastering display" in side_names or "content light" in side_names
    hdr_metadata = dolby_vision or hdr10_plus or static_hdr or "2094" in side_names
    transfer = stream.get("color_transfer")
    primaries = stream.get("color_primaries")
    # Match compress_mkv.sh's fixed stream-tag detector, not a guess from bit depth.
    detected_hdr = transfer in HDR_TRANSFERS or primaries == "bt2020"
    warnings = []

    if transfer in HDR_TRANSFERS:
        signal = HDR_TRANSFERS[transfer]
    elif primaries == "bt2020":
        signal = "BT.2020 (ambiguous)"
    elif hdr_metadata:
        signal = "HDR metadata only"
    elif transfer in SDR_TRANSFERS:
        signal = "SDR tags"
    else:
        signal = "unknown"

    for field in COLOR_FIELDS[:3]:
        if stream.get(field) in MISSING:
            warnings.append(f"Missing/unknown {field}")
    if transfer not in MISSING and transfer not in HDR_TRANSFERS and transfer not in SDR_TRANSFERS:
        warnings.append(f"Unclassified transfer: {transfer}")
    for field in COLOR_FIELDS:
        frame_value = frame.get(field)
        if frame_value not in MISSING and frame_value != stream.get(field):
            warnings.append(f"Stream/frame mismatch: {field}={stream.get(field)} vs {frame_value}")
    frame_hdr = frame.get("color_transfer") in HDR_TRANSFERS or frame.get("color_primaries") == "bt2020"
    if not detected_hdr and (hdr_metadata or frame_hdr):
        warnings.append("HDR evidence missed by compressor's stream-tag detector")
    if primaries == "bt2020" and transfer not in HDR_TRANSFERS:
        warnings.append("BT.2020 alone does not prove HDR; compressor assumes PQ")
    if transfer == "arib-std-b67":
        warnings.append("HLG would be relabeled PQ by compressor without transfer conversion")
    if transfer in HDR_TRANSFERS and primaries != "bt2020":
        warnings.append("PQ/HLG with missing or non-BT.2020 primaries; review before compressing")
    if (detected_hdr or hdr_metadata or frame_hdr) and stream.get("pix_fmt") in EIGHT_BIT_FORMATS:
        warnings.append("HDR evidence with 8-bit pixels; review source/previous transcode")
    if dolby_vision:
        warnings.append("Dolby Vision metadata is not explicitly preserved by compressor")
        for entry in side_data:
            if entry.get("side_data_type") == "DOVI configuration record" and entry.get("dv_profile") not in (7, 8):
                warnings.append(f"Dolby Vision profile {entry.get('dv_profile')}: verify HDR10 base-layer compatibility")
    if hdr10_plus:
        warnings.append("HDR10+ metadata is not explicitly preserved by compressor")
    if static_hdr:
        warnings.append("Mastering/CLL metadata is not explicitly preserved by compressor")
    if not frames:
        warnings.append("First frame unavailable; frame-only HDR metadata not checked")

    tags = metadata.get("format", {}).get("tags", {})
    compressed = any(key.upper() == "COMPRESSED_BY" and value == "compress_mkv" for key, value in tags.items())
    return {
        "signal": signal,
        "detected_hdr": detected_hdr,
        "compressed_by_script": compressed,
        "side_data_types": side_types,
        "warnings": warnings,
    }


def probe_movie(path):
    # Decode only the first video packet/frame, never the entire movie. Frame
    # side data exposes mastering/CLL and dynamic HDR absent from stream tags.
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-read_intervals", "%+#1", "-show_streams", "-show_frames",
            "-show_entries",
            "stream=codec_name,profile,width,height,pix_fmt,field_order,color_range,color_space,color_transfer,color_primaries"
            ":stream_tags:stream_side_data"
            ":frame=color_range,color_space,color_transfer,color_primaries"
            ":frame_side_data:format_tags=COMPRESSED_BY",
            "-of", "json", str(path),
        ],
        capture_output=True, text=True, timeout=60, check=True,
    )
    metadata = json.loads(result.stdout)
    return {"path": str(path), **inspect_metadata(metadata), "metadata": metadata, "probe_errors": result.stderr.strip()}


def audit_directory(root):
    records = []
    scan_errors = []
    for directory, dirs, filenames in os.walk(root, onerror=lambda error: scan_errors.append(str(error))):
        dirs.sort()
        for name in sorted(filenames):
            if Path(name).suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            path = Path(directory) / name
            try:
                records.append(probe_movie(path))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                detail = error.stderr if isinstance(error, subprocess.CalledProcessError) else str(error)
                records.append({"path": str(path), "error": detail.strip() or str(error)})
    return {"directory": str(root), "files": records, "scan_errors": scan_errors}


def summarize(report):
    files = report["files"]
    successful = [record for record in files if "error" not in record]
    inventory = {}
    for field in INVENTORY_FIELDS:
        inventory[field] = dict(Counter(record["metadata"]["streams"][0].get(field, "missing") for record in successful))
    inventory["side_data_type"] = dict(Counter(kind for record in successful for kind in record["side_data_types"]))
    return {
        "files": len(files),
        "probe_failures": len(files) - len(successful),
        "scan_errors": len(report["scan_errors"]),
        "files_with_warnings": sum(bool(record["warnings"] or record["probe_errors"]) for record in successful),
        "compressed_by_script": sum(record["compressed_by_script"] for record in successful),
        "signals": dict(Counter(record["signal"] for record in successful)),
        "warnings": dict(Counter(warning for record in successful for warning in record["warnings"])),
        "inventory": inventory,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Recursively inspect all movie files, including compressed/nocompress files")
    parser.add_argument("--json", action="store_true", help="Emit full stream/first-frame metadata and summary as JSON")
    args = parser.parse_args(argv)
    root = args.directory.expanduser().resolve()
    if not root.is_dir():
        parser.error(f"Not a directory: {root}")
    if not shutil.which("ffprobe"):
        parser.error("ffprobe is required")
    report = audit_directory(root)
    report["summary"] = summary = summarize(report)
    if args.json:
        json.dump(report, sys.stdout, indent=2)
        print()
    else:
        for record in report["files"]:
            if "error" in record:
                print(f"ERROR | {record['path']}\n  {record['error']}")
                continue
            stream = record["metadata"]["streams"][0]
            colors = "/".join(stream.get(field, "missing") for field in COLOR_FIELDS[:3])
            compressed = " | previously compressed" if record["compressed_by_script"] else ""
            print(f"{record['signal']} | {colors} | {stream.get('pix_fmt', 'missing')}{compressed} | {record['path']}")
            if record["side_data_types"]:
                print("  Side data: " + ", ".join(record["side_data_types"]))
            for warning in record["warnings"]:
                print(f"  WARNING: {warning}")
            if record["probe_errors"]:
                print(f"  FFPROBE: {record['probe_errors']}")
        for error in report["scan_errors"]:
            print(f"SCAN ERROR: {error}")
        print("\nSummary:")
        print(json.dumps(summary, indent=2))
    return int(bool(summary["probe_failures"] or summary["scan_errors"] or not summary["files"]))


if __name__ == "__main__":
    sys.exit(main())
