set -eu
name="$1"
shift
python "$WORK/time-engine.py"
cargo build --manifest-path "$WORK/timing/Cargo.toml" --locked --release -j2 > "$WORK/timing-build.log" 2>&1 || { tail -12 "$WORK/timing-build.log"; exit 1; }
PYTHONPATH=crates/parity python -u "$WORK/private-progress.py" --write --profile "$@" >"$WORK/private/$name.log" 2>&1
grep '^step-' "$WORK/private/$name.log"
