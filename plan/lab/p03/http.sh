#!/bin/bash
set -eu
d=$(mktemp -d)
trap 'python3 -c "import shutil,sys;shutil.rmtree(sys.argv[1])" "$d"' EXIT
mkdir "$d/src"
cp "$(dirname "$0")/http.rs" "$d/src/main.rs"
cat >"$d/Cargo.toml" <<'TOML'
[package]
name="local-transport-probe"
version="0.0.0"
edition="2024"
[dependencies]
reqwest={version="=0.12.28",default-features=false,features=["blocking"]}
TOML
cargo +1.99.1 run --offline --quiet --manifest-path "$d/Cargo.toml"
