#!/bin/bash
set -euo pipefail
export LC_ALL=C RUSTUP_TOOLCHAIN=1.99.1
p=$(dirname "$(realpath "$0")")
pdftotext -v 2>&1 | sed -n '1p'
pdftotext -f 5 -l 5 -layout mixed.pdf - | tr -d '\f'
pdfdetach -list mixed.pdf
pdfimages -list mixed.pdf
mkdir -p control/src
cp "$p/objects.rs" control/src/main.rs
cat >control/Cargo.toml <<'TOML'
[package]
name="test-associated"
version="0.0.0"
edition="2024"

[dependencies]
lopdf={version="=0.48.0",default-features=false}
[profile.dev]
debug=0
TOML
(cd control && cargo build --offline -j 4 -q)
control/target/debug/test-associated
