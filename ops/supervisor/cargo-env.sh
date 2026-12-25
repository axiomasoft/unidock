#!/usr/bin/env bash
# Shared Cargo environment for unidock supervisor workers.
export CARGO_INCREMENTAL=0
export CARGO_PROFILE_DEV_DEBUG=0
export CARGO_PROFILE_TEST_DEBUG=0
export CARGO_PROFILE_DEV_STRIP=symbols
export CARGO_PROFILE_TEST_STRIP=symbols
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-6}"
export RAYON_NUM_THREADS="${RAYON_NUM_THREADS:-4}"
export RUST_TEST_THREADS="${RUST_TEST_THREADS:-4}"
export CARGO_NET_OFFLINE=true
unset RUSTFLAGS

if command -v lld >/dev/null 2>&1 || command -v ld.lld >/dev/null 2>&1; then
  export CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS="-C link-arg=-fuse-ld=lld -C link-arg=-Wl,--threads=4 -C link-arg=-Wl,--gc-sections"
else
  export CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_RUSTFLAGS="-C link-arg=-Wl,--gc-sections"
fi
