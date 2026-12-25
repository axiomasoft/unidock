#!/usr/bin/env bash
# Safe disk guard and container reaper for unidock supervisor runs.
# Usage:
#   disk-guard.sh [--prune|--reap-only|--check-only] [--min-gb <N>] [--soft-gb <N>]
set -euo pipefail

STATE_DIR="${UNIDOCK_SUPERVISOR_STATE_DIR:-$HOME/.local/state/unidock-supervisor}"
MIN_GB="${UNIDOCK_DISK_MIN_GB:-15}"
SOFT_GB="${UNIDOCK_DISK_SOFT_GB:-25}"
MODE="prune"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --prune) MODE="prune"; shift ;;
    --reap-only) MODE="reap"; shift ;;
    --check-only) MODE="check"; shift ;;
    --min-gb) MIN_GB="$2"; shift 2 ;;
    --soft-gb) SOFT_GB="$2"; shift 2 ;;
    -h|--help) sed -n '2,4p' "$0"; exit 0 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

mkdir -p "$STATE_DIR"

reap_dead_unidock_containers() {
  command -v docker >/dev/null 2>&1 || return 0
  local name status
  while IFS=$'\t' read -r name status; do
    [[ -z "$name" ]] && continue
    [[ "$status" == Exited* || "$status" == Dead* ]] || continue
    docker rm -v "$name" >/dev/null 2>&1 || true
  done < <(docker ps -a --format '{{.Names}}\t{{.Status}}' 2>/dev/null | grep -E '^unidock-' || true)
}

avail_gb_for_state() {
  local kb
  kb=$(df --output=avail "$STATE_DIR" | tail -n 1 | tr -d ' ')
  echo $((kb / 1024 / 1024))
}

prune_cargo_target() {
  local target_dir="$STATE_DIR/cargo-target"
  [[ -d "$target_dir" ]] || return 0
  if [[ -L "$target_dir" || -L "$target_dir/debug" || -L "$target_dir/debug/deps" ]]; then
    echo "DISK_GUARD_SKIP: symlink inside $target_dir" >&2
    return 0
  fi
  rm -rf "$target_dir/debug/incremental" 2>/dev/null || true
  [[ -d "$target_dir/debug/deps" ]] || return 0

  local grace=7200
  if (( $(avail_gb_for_state) < SOFT_GB )); then
    grace=0
  fi
  python3 - "$target_dir/debug/deps" "$grace" <<'PY' || true
import collections
import os
import stat
import sys
import time

deps_dir = sys.argv[1]
cutoff = time.time() - int(sys.argv[2])
keep_bins = ("unidock", "reader-worker", "reader_worker", "pdf-render-worker", "pdf_render_worker")

by_prefix_hash = collections.defaultdict(lambda: collections.defaultdict(list))
removed_bins = 0
freed_bins = 0

for entry in os.scandir(deps_dir):
    if not entry.is_file(follow_symlinks=False):
        continue
    name = entry.name
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        continue
    root, ext = os.path.splitext(name)

    if ext == "" and (st.st_mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)):
        if st.st_nlink == 1 and st.st_size > 20 * 1024 * 1024 and not name.startswith(keep_bins):
            try:
                os.unlink(entry.path)
                removed_bins += 1
                freed_bins += st.st_size
            except OSError:
                pass
        continue

    if ext not in (".rlib", ".rmeta", ".so", ".d") or "-" not in root:
        continue
    prefix, suffix = root.rsplit("-", 1)
    if len(suffix) != 16:
        continue
    if ext == ".d" and any(os.path.isfile(os.path.join(deps_dir, "lib" + root + e)) for e in (".rmeta", ".rlib", ".so")):
        prefix = "lib" + prefix
    by_prefix_hash[prefix][suffix].append((st.st_mtime, entry.path, st.st_size, st.st_nlink))

removed_deps = 0
freed_deps = 0
for prefix, hash_map in by_prefix_hash.items():
    is_workspace = prefix.startswith(("unidock", "libunidock", "reader_worker", "pdf_render_worker"))
    keep = 2 if is_workspace else 3
    if len(hash_map) <= keep:
        continue
    ranked = sorted(hash_map.items(), key=lambda kv: max(item[0] for item in kv[1]), reverse=True)
    for _, files in ranked[keep:]:
        if any(mtime > cutoff or links > 1 for mtime, _, _, links in files):
            continue
        for _, path, sz, _ in files:
            try:
                os.unlink(path)
                removed_deps += 1
                freed_deps += sz
            except OSError:
                pass

if removed_bins or removed_deps:
    print(
        f"DISK_GUARD_PRUNE: removed {removed_bins} test bins ({freed_bins // 1048576} MB) "
        f"+ {removed_deps} stale artifacts ({freed_deps // 1048576} MB)"
    )
PY
}

if [[ "$MODE" != "check" ]]; then
  reap_dead_unidock_containers
fi
if [[ "$MODE" == "prune" ]]; then
  prune_cargo_target
fi

if [[ -f "$STATE_DIR/DISK_STOP" ]]; then
  echo "DISK_GUARD_ABORT: $STATE_DIR/DISK_STOP sentinel is set" >&2
  exit 1
fi

AVAIL_GB=$(avail_gb_for_state)
if (( AVAIL_GB < MIN_GB )); then
  echo "DISK_GUARD_ABORT: only ${AVAIL_GB}GB free on $STATE_DIR (<${MIN_GB}GB)" >&2
  exit 1
fi
if (( AVAIL_GB < SOFT_GB )); then
  echo "DISK_GUARD_OK: ${AVAIL_GB}GB free on $STATE_DIR (below soft ${SOFT_GB}GB)"
else
  echo "DISK_GUARD_OK: ${AVAIL_GB}GB free on $STATE_DIR"
fi
