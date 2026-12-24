#!/bin/bash
# A separate negative control. No patches in the caller's Cargo.toml.
set -euo pipefail
export RUSTUP_TOOLCHAIN=1.99.1
mkdir plain
mkdir plain/src
cp probe/src/main.rs plain/src/
cp src/Cargo.lock plain/
sed '/^\[patch.crates-io\]/,$d' probe/Cargo.toml >plain/Cargo.toml
if (cd plain && cargo build --target-dir ../probe/target -j 4) >plain.log 2>&1; then
  echo 'plain build OK'
else
  echo 'plain build failed'
  grep -E '^error|feature .*external-cmaps|^ *--> .*crates/' plain.log | head -24 || tail -6 plain.log
fi
