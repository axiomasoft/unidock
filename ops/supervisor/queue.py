#!/usr/bin/env python3
"""Sequential backlog queue and preflight helper for the unidock supervisor."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKLOG_DIR = REPO_ROOT / "backlog"
STATE_DIR = Path(
    os.environ.get(
        "UNIDOCK_SUPERVISOR_STATE_DIR",
        str(Path.home() / ".local/state/unidock-supervisor"),
    )
).expanduser()
STATE_FILE = STATE_DIR / "state.json"

EXCLUDED_EXTERNAL: tuple[str, ...] = (
    "gpu-hybrid-qualification",
    "d15-independent-acceptance",
    "e14-physical-deletion-signoff",
)


@dataclass(frozen=True)
class TaskSpec:
    order: int
    wave: int
    slug: str
    pg19: bool
    research: tuple[str, ...]
    skills: tuple[str, ...]
    deps: tuple[str, ...]


QUEUE: tuple[TaskSpec, ...] = (
    TaskSpec(
        order=1,
        wave=1,
        slug="core-concurrency-sandbox-verification",
        pg19=True,
        research=("11", "01"),
        skills=("unidock-core-dev",),
        deps=(),
    ),
    TaskSpec(
        order=2,
        wave=1,
        slug="document-ir-pg19-evolution",
        pg19=True,
        research=("01", "04", "05"),
        skills=("unidock-core-dev",),
        deps=("core-concurrency-sandbox-verification",),
    ),
    TaskSpec(
        order=3,
        wave=2,
        slug="pdf-internals-gatekeeper-render-sandbox",
        pg19=False,
        research=("05", "03"),
        skills=("unidock-core-dev",),
        deps=("core-concurrency-sandbox-verification", "document-ir-pg19-evolution"),
    ),
    TaskSpec(
        order=4,
        wave=2,
        slug="spreadsheets-formulas-core-neutrality",
        pg19=False,
        research=("06",),
        skills=("unidock-core-dev", "unidock-extension-dev"),
        deps=("core-concurrency-sandbox-verification", "document-ir-pg19-evolution"),
    ),
    TaskSpec(
        order=5,
        wave=3,
        slug="scan-geometry-reversible-pipeline",
        pg19=False,
        research=("02",),
        skills=("unidock-core-dev",),
        deps=("document-ir-pg19-evolution", "pdf-internals-gatekeeper-render-sandbox"),
    ),
    TaskSpec(
        order=6,
        wave=3,
        slug="hybrid-table-structure-recognition",
        pg19=False,
        research=("03",),
        skills=("unidock-core-dev",),
        deps=("pdf-internals-gatekeeper-render-sandbox", "scan-geometry-reversible-pipeline"),
    ),
    TaskSpec(
        order=7,
        wave=3,
        slug="multipage-stitching-and-pss",
        pg19=True,
        research=("04",),
        skills=("unidock-core-dev", "unidock-extension-dev"),
        deps=("document-ir-pg19-evolution", "hybrid-table-structure-recognition"),
    ),
    TaskSpec(
        order=8,
        wave=4,
        slug="local-ml-ocr-and-exact-unlearning",
        pg19=False,
        research=("07",),
        skills=("unidock-core-dev",),
        deps=("scan-geometry-reversible-pipeline", "hybrid-table-structure-recognition"),
    ),
    TaskSpec(
        order=9,
        wave=4,
        slug="blind-first-vlm-cascade-and-routing",
        pg19=False,
        research=("08", "07", "03"),
        skills=("unidock-core-dev",),
        deps=("local-ml-ocr-and-exact-unlearning", "multipage-stitching-and-pss"),
    ),
    TaskSpec(
        order=10,
        wave=4,
        slug="global-math-verification-solver",
        pg19=False,
        research=("09",),
        skills=("unidock-core-dev", "unidock-extension-dev"),
        deps=(
            "document-ir-pg19-evolution",
            "multipage-stitching-and-pss",
            "blind-first-vlm-cascade-and-routing",
        ),
    ),
    TaskSpec(
        order=11,
        wave=4,
        slug="calibrated-uncertainty-clustered-ltt-drift",
        pg19=True,
        research=("10", "07", "08", "12"),
        skills=("unidock-core-dev",),
        deps=(
            "local-ml-ocr-and-exact-unlearning",
            "blind-first-vlm-cascade-and-routing",
            "global-math-verification-solver",
        ),
    ),
    TaskSpec(
        order=12,
        wave=5,
        slug="domain-modules-v2-isolation-extraction",
        pg19=True,
        research=("12", "06"),
        skills=("unidock-core-dev", "unidock-extension-dev"),
        deps=(
            "core-concurrency-sandbox-verification",
            "document-ir-pg19-evolution",
            "spreadsheets-formulas-core-neutrality",
            "global-math-verification-solver",
            "calibrated-uncertainty-clustered-ltt-drift",
        ),
    ),
    TaskSpec(
        order=13,
        wave=5,
        slug="synthetic-chaos-benchmark-and-eval-hardening",
        pg19=False,
        research=("13", "10"),
        skills=("unidock-core-dev",),
        deps=(
            "pdf-internals-gatekeeper-render-sandbox",
            "spreadsheets-formulas-core-neutrality",
            "calibrated-uncertainty-clustered-ltt-drift",
            "domain-modules-v2-isolation-extraction",
        ),
    ),
)

TASKS_BY_SLUG: dict[str, TaskSpec] = {task.slug: task for task in QUEUE}
VALID_STATUSES = ("pending", "running", "candidate", "done", "blocked")
REQUIRED_TOOLS = ("git", "agy", "python3", "rustc", "cargo", "systemd-run", "flock", "docker", "bwrap")


def _load_state() -> dict[str, dict[str, object]]:
    if not STATE_FILE.is_file():
        return {"tasks": {}}
    raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), dict):
        raise ValueError(f"invalid state file structure: {STATE_FILE}")
    return raw


def _save_state(state: dict[str, dict[str, object]]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = STATE_FILE.with_name(f".{STATE_FILE.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, STATE_FILE)


def _task_entry(state: dict[str, dict[str, object]], slug: str) -> dict[str, object]:
    tasks = state.get("tasks", {})
    entry = tasks.get(slug) if isinstance(tasks, dict) else None
    return entry if isinstance(entry, dict) else {}


def _effective_status(state: dict[str, dict[str, object]], task: TaskSpec) -> str:
    readme = BACKLOG_DIR / task.slug / "README.md"
    status = str(_task_entry(state, task.slug).get("status") or "pending")
    if status == "done" or not readme.is_file():
        return "done"
    return status


def _task_payload(state: dict[str, dict[str, object]], task: TaskSpec) -> dict[str, object]:
    entry = _task_entry(state, task.slug)
    data = asdict(task)
    data["spec"] = f"backlog/{task.slug}/README.md"
    data["total"] = len(QUEUE)
    data["status"] = _effective_status(state, task)
    data["sha"] = entry.get("sha")
    data["round"] = entry.get("round")
    data["note"] = entry.get("note")
    data["updated_utc"] = entry.get("updated_utc")
    data["excluded_external"] = list(EXCLUDED_EXTERNAL)
    return data


def _git_out(*args: str) -> str:
    git_bin = shutil.which("git")
    if git_bin is None:
        raise FileNotFoundError("git executable not found on PATH")
    return subprocess.check_output([git_bin, "-C", str(REPO_ROOT), *args], text=True).strip()  # noqa: S603


def cmd_preflight(_args: argparse.Namespace) -> int:
    tools = {name: shutil.which(name) for name in REQUIRED_TOOLS}
    missing_tools = [name for name, path in tools.items() if path is None]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(STATE_DIR).free // (1024**3)
    branch = _git_out("branch", "--show-current")
    dirty_lines = [ln for ln in _git_out("status", "--porcelain").splitlines() if ln.strip()]
    scratch_rc = subprocess.run(  # noqa: S603
        [sys.executable, "-B", "ops/scratch.py", "status"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    state = _load_state()
    missing_specs = [
        task.slug
        for task in QUEUE
        if _effective_status(state, task) != "done" and not (BACKLOG_DIR / task.slug / "README.md").is_file()
    ]
    blockers: list[str] = []
    if missing_tools:
        blockers.append(f"missing_tools:{','.join(missing_tools)}")
    if branch != "main":
        blockers.append(f"branch:{branch}")
    if dirty_lines:
        blockers.append(f"dirty_files:{len(dirty_lines)}")
    if free_gb < 15:
        blockers.append(f"disk_free_gb:{free_gb}")
    if scratch_rc.returncode != 0:
        blockers.append("scratch_not_clean")
    if missing_specs:
        blockers.append(f"missing_specs:{','.join(missing_specs)}")
    report = {
        "ok": not blockers,
        "repo": str(REPO_ROOT),
        "state_dir": str(STATE_DIR),
        "branch": branch,
        "head": _git_out("rev-parse", "--short=12", "HEAD"),
        "dirty_files": len(dirty_lines),
        "free_gb": free_gb,
        "scratch_ok": scratch_rc.returncode == 0,
        "tools": {k: bool(v) for k, v in tools.items()},
        "queue_total": len(QUEUE),
        "excluded_external": list(EXCLUDED_EXTERNAL),
        "blockers": blockers,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not blockers else 1


def cmd_list(_args: argparse.Namespace) -> int:
    state = _load_state()
    done = 0
    print(f"{'#':>2}  {'W':<2}  {'PG19':<4}  {'STATUS':<9}  {'SHA':<12}  SLUG")
    for task in QUEUE:
        status = _effective_status(state, task)
        if status == "done":
            done += 1
        sha = str(_task_entry(state, task.slug).get("sha") or "-")[:12]
        pg = "yes" if task.pg19 else "no"
        print(f"{task.order:>2}  W{task.wave:<1}  {pg:<4}  {status:<9}  {sha:<12}  {task.slug}")
    print(f"progress: {done}/{len(QUEUE)} (excluded external: {', '.join(EXCLUDED_EXTERNAL)})")
    return 0


def cmd_next(args: argparse.Namespace) -> int:
    state = _load_state()
    statuses = {task.slug: _effective_status(state, task) for task in QUEUE}
    for task in QUEUE:
        if statuses[task.slug] == "blocked":
            if args.json:
                print(json.dumps({"state": "BLOCKED", "task": _task_payload(state, task)}, ensure_ascii=False))
            else:
                print(f"BLOCKED:{task.slug}")
            return 2
    for task in QUEUE:
        if statuses[task.slug] == "done":
            continue
        if all(statuses[dep] == "done" for dep in task.deps):
            if args.json:
                print(json.dumps(_task_payload(state, task), ensure_ascii=False, indent=2))
            else:
                print(task.slug)
            return 0
    remaining = [task.slug for task in QUEUE if statuses[task.slug] != "done"]
    if remaining:
        msg = f"STALLED:{','.join(remaining)}"
        print(json.dumps({"state": "STALLED", "remaining": remaining}) if args.json else msg)
        return 2
    print(json.dumps({"state": "ALL_DONE", "total": len(QUEUE)}) if args.json else "ALL_DONE")
    return 0


def cmd_info(args: argparse.Namespace) -> int:
    task = TASKS_BY_SLUG.get(args.slug)
    if task is None:
        raise SystemExit(f"unknown task slug: {args.slug}")
    print(json.dumps(_task_payload(_load_state(), task), ensure_ascii=False, indent=2))
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    if args.slug not in TASKS_BY_SLUG:
        raise SystemExit(f"unknown task slug: {args.slug}")
    state = _load_state()
    tasks = state.setdefault("tasks", {})
    if not isinstance(tasks, dict):
        raise ValueError("state['tasks'] must be a dict")
    entry = dict(_task_entry(state, args.slug))
    entry["status"] = args.status
    if args.sha is not None:
        entry["sha"] = args.sha
    if args.round is not None:
        entry["round"] = args.round
    if args.note is not None:
        entry["note"] = args.note
    entry["updated_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    tasks[args.slug] = entry
    _save_state(state)
    print(json.dumps({"slug": args.slug, **entry}, ensure_ascii=False))
    return 0


def cmd_retire(args: argparse.Namespace) -> int:
    slug = args.slug
    if slug not in TASKS_BY_SLUG:
        raise SystemExit(f"unknown task slug: {slug}")
    task_dir = BACKLOG_DIR / slug
    if task_dir.is_dir():
        shutil.rmtree(task_dir)
    link_re = re.compile(rf"\[([^\]]+)\]\(\.\./{re.escape(slug)}/README\.md(?:#[^)]*)?\)")
    for other in sorted(BACKLOG_DIR.glob("*/README.md")):
        text = other.read_text(encoding="utf-8")
        updated = link_re.sub(r"`\1` (завершено)", text)
        if updated != text:
            other.write_text(updated, encoding="utf-8")
    index = BACKLOG_DIR / "README.md"
    if index.is_file():
        idx_re = re.compile(rf"\[([^\]]+)\]\({re.escape(slug)}/README\.md(?:#[^)]*)?\)")
        idx_text = index.read_text(encoding="utf-8")
        idx_updated = idx_re.sub(r"`\1` (завершено)", idx_text)
        if idx_updated != idx_text:
            index.write_text(idx_updated, encoding="utf-8")
    print(f"retired:{slug}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("preflight", help="check tools, git state, disk and backlog specs")
    sub.add_parser("list", help="list all 13 queued engineering tasks")
    nxt = sub.add_parser("next", help="print next runnable task slug")
    nxt.add_argument("--json", action="store_true", help="emit JSON payload")
    info = sub.add_parser("info", help="emit JSON metadata for a single task")
    info.add_argument("slug")
    mark = sub.add_parser("mark", help="update task status in state.json")
    mark.add_argument("slug")
    mark.add_argument("--status", required=True, choices=VALID_STATUSES)
    mark.add_argument("--sha")
    mark.add_argument("--round", type=int)
    mark.add_argument("--note")
    retire = sub.add_parser("retire-task", help="remove completed task dir and rewrite incoming links")
    retire.add_argument("slug")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    handlers = {
        "preflight": cmd_preflight,
        "list": cmd_list,
        "next": cmd_next,
        "info": cmd_info,
        "mark": cmd_mark,
        "retire-task": cmd_retire,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
