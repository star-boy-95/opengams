#!/bin/sh
set -eu
cd "$(dirname "$0")"
export CARGO_PROFILE_RELEASE_OPT_LEVEL=s CARGO_PROFILE_RELEASE_STRIP=true CARGO_PROFILE_RELEASE_LTO=true
# Reuse the native FFI declarations. Resolve the 14 HiGHS functions at instantiation.
export RUSTFLAGS="--cfg has_highs -C link-arg=--max-memory=536870912"
cargo rustc --locked -j 2 --release --target wasm32-wasip1 --features solvers,progress -p opengams-web -- -C link-arg=--allow-undefined
mkdir -p dist/wasi
cp "${CARGO_TARGET_DIR:-../target}/wasm32-wasip1/release/opengams_web.wasm" dist/engine.wasm
cp node_modules/@bjorn3/browser_wasi_shim/dist/*.js dist/wasi/
cp node_modules/highs/build/highs.mjs node_modules/highs/build/highs.wasm dist/
cp ../THIRD_PARTY_LICENSES dist/licenses.txt
cp index.html app.js records.js style.css highs.js worker.js manifest.webmanifest icon.svg dist/
node assets.mjs
