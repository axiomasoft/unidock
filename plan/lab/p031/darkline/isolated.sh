#!/bin/bash
# Linux, fresh temporary working directory prepared by fetch + build + run.
set -euo pipefail
lab=$(dirname "$(realpath "$0")")
timeout 120 bwrap --die-with-parent --unshare-net --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
  --ro-bind "$PWD" /demo --chdir /demo --tmpfs /tmp --dev /dev --proc /proc --clearenv --setenv RAYON_NUM_THREADS 3 \
  /demo/probe/target/debug/fs-test >replay.log
diff -u <(sed -n '/^long complete/,/^reader-3d$/p' "$lab/results.txt" | sed '/^reader-3d$/d') replay.log
echo 'network namespace replay matched'
