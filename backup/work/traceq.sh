set -eu
python "$WORK/inspect-qcp.py" && cargo build --manifest-path "$WORK/timing/Cargo.toml" --locked --release -j1 > "$WORK/inspect-build.log" 2>&1 || { tail -12 "$WORK/inspect-build.log"; exit 1; }
PYTHONPATH=crates/parity python -u "$WORK/private-progress.py" --profile step-001 >"$WORK/private/traceq.log" 2>&1
grep -E '^TRACE|^step-' "$WORK/private/traceq.log"
