# Backup of the Rust engine work

Not part of the engine. Start with `crates/STATUS.md`.

- `briefs/engine.md`: the brief (from /data/workspace/zcode/briefs).
- `out/engine-status.redacted.md`: progress log, private-run details removed.
- `work/`: helper scripts from /data/workspace/engine. They expect `WORK` to
  point at that folder and are run from the repository root. Line numbers and
  one index in `time-engine.py` and `rowdiff.py` are replaced by 0; set them
  again before use.

Not saved, to be made again: the venv, the HiGHS library and MPFR header,
reference observations (`oracle/`), recorded test jobs (`cases/`), the public
corpus cache, group results, logs, binaries, and everything private (project
copy, captured inputs and snapshots).
