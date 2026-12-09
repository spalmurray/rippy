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

