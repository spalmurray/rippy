# rippy
Wrapper around makemkv for more easily ripping dvds and blu-rays.

This is a poorly written program, use at own risk lol.

Main useful features:
  - With movies, will list all titles sorted by runtime.
  - With shows, will loop over multiple episodes on the same disc, formatting
    episode titles nicely. *(Update: I have found that some shows do not order their episodes nicely on the disc, so reordering may be necessary)*

## Compression logging

`compress_mkv.sh` appends timestamped events to `compress_mkv.log` in the
working directory where you invoke it. It records run options, compression
starts/results, skip reasons, discarded outputs, failures, and a final summary
with separate compressed/skipped/discarded counts. Size totals cover compression
attempts only. ffmpeg and rsync progress stays on the console, out of the log.

Watch important events during a run with `tail -f compress_mkv.log`.

## Temporary encoding files

Encoded output is staged in `/tmp` by default. Override it with an existing,
writable directory on a filesystem with enough space for one compressed file:

```bash
./compress_mkv.sh /path/to/input.mkv --tmp-dir=/path/to/scratch
# To use the directory you launch the script from:
./compress_mkv.sh /path/to/input.mkv --tmp-dir=.
```

`--tmp-dir /path/to/scratch` is also supported. Finished output is still copied
back beside the input (or over it with `--overwrite`). Temporary files are removed
after successful copying or discarding; interrupted/failed runs may leave them.

## HDR detection and library audit

HDR detection reads PQ/HLG transfer tags, falling back to BT.2020 primaries.
It explicitly excludes ffprobe side data so Dolby Vision metadata cannot add
CSV separators to the tag values and cause HDR movies to be treated as SDR.
Interlaced-video detection also excludes side data when reading field order,
so interlaced inputs are deinterlaced before encoding or tone mapping.
Restart any already-running compression batch to load the fixed detectors.

Audit every movie recursively without encoding or modifying media:

```bash
python3 audit_hdr.py /path/to/movies
# Full metadata plus a tag/side-data inventory, suitable for further analysis:
python3 audit_hdr.py /path/to/movies --json > hdr_audit.json
```

The audit includes compressed files, `nocompress` directories, and common video
extensions (case-insensitive). It reports every file's color tags, pixel format,
HDR detection result, side-data types, and warnings for missing/ambiguous tags,
stream/frame disagreements, and HDR metadata the compressor does not explicitly
preserve. Probe failures are reported without stopping the scan; failures,
inaccessible directories, or no movie files cause a nonzero exit status.

Only the first video packet/frame is sampled for frame-level metadata, so this
is not proof that metadata is absent elsewhere in a movie. HDR10+ and Dolby Vision
are not guaranteed to survive compression. HLG is currently relabeled PQ without
conversion, and BT.2020 alone does not prove HDR; both cases are flagged for review.
Files already overwritten with incorrect SDR tags cannot reliably be identified
or repaired from those tags alone; compare against an original copy.

Run regression tests with `python3 -m unittest discover -s tests`.

