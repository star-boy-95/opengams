set -eu
python "$WORK/inspect-rows.py"
cargo build --manifest-path "$WORK/timing/Cargo.toml" --locked --release -j2 > "$WORK/inspect-build.log" 2>&1 || { tail -12 "$WORK/inspect-build.log"; exit 1; }
export OG_PRIVATE_INSPECT="$WORK/private/row$1.json"
PYTHONPATH=crates/parity python -u "$WORK/private-progress.py" --profile "step-$1" >"$WORK/private/inspect$1.log" 2>&1
grep '^step-' "$WORK/private/inspect$1.log"
