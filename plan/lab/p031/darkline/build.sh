#!/bin/bash
# In an empty temporary directory containing the pinned Darkline source in src/.
set -euo pipefail
export RUSTUP_TOOLCHAIN=1.99.1
lab=$(dirname "$(realpath "$0")")
mkdir -p probe/src
cp src/Cargo.lock probe/Cargo.lock
cp "$lab/main.rs" probe/src/main.rs
cat >probe/Cargo.toml <<'TOML'
[package]
name="fs-test"
version="0.0.0"
edition="2024"

[dependencies]
reader-core = {path="../src/crates/core", features=["ocr"]}
reader-ocr = {path="../src/crates/ocr", default-features=false, features=["paddle"]}
reader-export = {path="../src/crates/export"}
reader-ops = {path="../src/crates/ops",default-features=false}
serde_json="1"

[profile.dev]
debug=0
opt-level=1
incremental=false

[profile.dev.package.rten]
opt-level=3
TOML
sed -n '/^\[patch.crates-io\]/,$p' src/Cargo.toml | grep -v '^#' | sed 's@path = "vendor/@path = "../src/vendor/@g' >>probe/Cargo.toml
cd probe
cargo build -j 4
