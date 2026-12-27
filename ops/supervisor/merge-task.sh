#!/usr/bin/env bash
# Safe integrator for completed supervisor tasks into main.
# Usage:
#   merge-task.sh --task <slug> [--round <N>] [--remove-backlog] [--dry-run]
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/../.." && pwd)
STATE_DIR="${UNIDOCK_SUPERVISOR_STATE_DIR:-$HOME/.local/state/unidock-supervisor}"

TASK=""
ROUND=""
REMOVE_BACKLOG=0
DRY_RUN=0

usage() {
  sed -n '2,4p' "$0" >&2
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --task) TASK="$2"; shift 2 ;;
    --round) ROUND="$2"; shift 2 ;;
    --remove-backlog) REMOVE_BACKLOG=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage ;;
    *) echo "Unknown arg: $1" >&2; usage ;;
  esac
done

[[ -n "$TASK" ]] || usage

BRANCH="supervisor/$TASK"
WT="$STATE_DIR/worktrees/$TASK"
LOG_DIR="$STATE_DIR/logs"

if [[ -n "$ROUND" ]]; then
  META_FILE="$LOG_DIR/${TASK}-r${ROUND}-meta.json"
else
  META_FILE=$(ls -1t "$LOG_DIR/${TASK}-r"*-meta.json 2>/dev/null | head -n 1 || true)
fi

[[ -n "$META_FILE" && -r "$META_FILE" ]] || { echo "MERGE_ABORT: missing meta file for $TASK" >&2; exit 1; }

read -r META_ROUND META_SHA META_OK META_DIRTY META_COMMITS < <(
  python3 - "$META_FILE" "$TASK" <<'PYM'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
if d.get("task") != sys.argv[2]:
    raise SystemExit("meta task mismatch")
print(
    d.get("round", 1),
    d.get("candidate_sha", ""),
    "1" if d.get("post_gate_ok") else "0",
    d.get("dirty_files", 1),
    d.get("commits_ahead", 0),
)
PYM
)

BRANCH_SHA=$(git -C "$REPO_ROOT" rev-parse "$BRANCH" 2>/dev/null || true)
if (( DRY_RUN == 1 )); then
  cat <<SUMMARY
[DRY-RUN] merge-task.sh
  TASK      : $TASK (round=$META_ROUND)
  BRANCH    : $BRANCH -> ${BRANCH_SHA:-MISSING}
  META      : $META_FILE (ok=$META_OK, commits=$META_COMMITS, dirty=$META_DIRTY)
  RETIRE    : $REMOVE_BACKLOG
SUMMARY
  exit 0
fi

[[ "$META_OK" == "1" ]] || { echo "MERGE_ABORT: post_gate_ok=false in $META_FILE" >&2; exit 1; }
[[ "$META_DIRTY" == "0" ]] || { echo "MERGE_ABORT: dirty_files=$META_DIRTY in $META_FILE" >&2; exit 1; }
(( META_COMMITS > 0 )) || { echo "MERGE_ABORT: commits_ahead=0 in $META_FILE" >&2; exit 1; }
[[ -n "$BRANCH_SHA" && "$BRANCH_SHA" == "$META_SHA" ]] || {
  echo "MERGE_ABORT: branch SHA ($BRANCH_SHA) != meta candidate_sha ($META_SHA)" >&2
  exit 1
}

mkdir -p "$STATE_DIR"
exec 6>"$STATE_DIR/.merge.lock"
flock -x 6

CURRENT_BRANCH=$(git -C "$REPO_ROOT" branch --show-current)
[[ "$CURRENT_BRANCH" == "main" ]] || { echo "MERGE_ABORT: repo on '$CURRENT_BRANCH', expected 'main'" >&2; exit 1; }
if [[ -n "$(git -C "$REPO_ROOT" status --porcelain)" ]]; then
  echo "MERGE_ABORT: main worktree has uncommitted changes" >&2
  exit 1
fi

PRE_MERGE_HEAD=$(git -C "$REPO_ROOT" rev-parse HEAD)
if git -C "$REPO_ROOT" merge-base --is-ancestor "$PRE_MERGE_HEAD" "$BRANCH"; then
  git -C "$REPO_ROOT" merge --ff-only "$BRANCH"
else
  COMMITS=$(git -C "$REPO_ROOT" rev-list --reverse "main..${BRANCH}")
  [[ -n "$COMMITS" ]] || { echo "MERGE_ABORT: no commits on $BRANCH ahead of main" >&2; exit 1; }
  for c in $COMMITS; do
    if ! git -C "$REPO_ROOT" cherry-pick "$c"; then
      git -C "$REPO_ROOT" cherry-pick --abort 2>/dev/null || true
      git -C "$REPO_ROOT" reset --hard "$PRE_MERGE_HEAD"
      echo "MERGE_ABORT: cherry-pick conflict on $c; rolled back to ${PRE_MERGE_HEAD:0:12}" >&2
      exit 1
    fi
  done
fi

if (( REMOVE_BACKLOG == 1 )); then
  python3 -B "$SCRIPT_DIR/queue.py" retire-task "$TASK"
  git -C "$REPO_ROOT" add -A backlog/
  if ! git -C "$REPO_ROOT" diff --cached --quiet; then
    git -C "$REPO_ROOT" commit -m "chore(backlog): retire completed $TASK"
  fi
fi

# Final verification on main.
(
  cd -- "$REPO_ROOT"
  python3 -B -m tests.check_repo
  python3 -B -m unittest tests.unit.test_package_boundary
  python3 -B ops/scratch.py status
)

MERGED_SHA=$(git -C "$REPO_ROOT" rev-parse HEAD)
python3 -B "$SCRIPT_DIR/queue.py" mark "$TASK" --status "done" --sha "$MERGED_SHA" --round "$META_ROUND" >/dev/null
printf -- '- [DONE] %s · sha=%s · R%s · utc=%s\n' \
  "$TASK" "${MERGED_SHA:0:12}" "$META_ROUND" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$STATE_DIR/PROGRESS.md"

git -C "$REPO_ROOT" worktree remove --force "$WT" 2>/dev/null || rm -rf "$WT" 2>/dev/null || true
git -C "$REPO_ROOT" branch -D "$BRANCH" 2>/dev/null || true
"$SCRIPT_DIR/disk-guard.sh" --prune

NEXT_TASK=$(python3 -B "$SCRIPT_DIR/queue.py" next || true)
echo "✓ [$TASK] DONE · sha=${MERGED_SHA:0:12} · merged_into=main · next=${NEXT_TASK}"
