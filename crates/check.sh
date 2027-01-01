#!/bin/sh
# From the repository root, with the reference dependencies on sys.path.
set -eu
cargo fmt --all --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --locked --bin ogrun
cargo check --locked --target wasm32-unknown-unknown -p opengams-engine --no-default-features --lib
cargo check --locked --target wasm32-unknown-unknown -p opengams-engine --lib
cargo check --locked --target wasm32-unknown-unknown -p opengams-web --features solvers
python -m unittest discover -s crates/parity
