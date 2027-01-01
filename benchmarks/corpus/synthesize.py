"""CLI to build, audit, approve, and verify the 71-document corpus reference-snapshot/1 archive."""

from __future__ import annotations

import argparse
import json
import time
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from adapters.common.reference_review import effective_status
from adapters.common.review_revision import RevisionConflict, archive_writer, read_revision
from benchmarks.corpus.audit_pack import write_visual_dump_entry, write_visual_manifest
from benchmarks.corpus.core import ARCHIVE, ROOT, documents, prepare, scan
from benchmarks.corpus.snapshot_native import (
    DEFAULT_WORKER_BIN,
    read_native_document,
    synthesize_native_snapshot,
)
from benchmarks.corpus.snapshot_visual import (
    VISUAL_CACHE_DIR,
    synthesize_visual_local,
    synthesize_visual_with_provider,
)
from tools.eval.comparator import TwoLevelComparator
from tools.eval.snapshots import (
    ReviewScope,
    approve_snapshot,
    load_archive,
    review_report,
    save_snapshot,
    validate_family_splits,
    validate_snapshot,
    write_sha256sums,
)

SNAPSHOTS_DIR = ROOT / "corpus/snapshots"
AUDIT_REPORT = ROOT / "target/reports/corpus-synthesis-audit.json"
VISUAL_FORMATS = frozenset({"pdf", "jpg"})


def _load_docs(codes: Sequence[str] | None = None, *, only_native: bool = False, only_visual: bool = False) -> list[dict[str, Any]]:
    index, _ = scan(ARCHIVE, True)
    docs = list(documents(index))
    if codes:
        wanted = set(codes)
        docs = [d for d in docs if d["code"] in wanted]
    if only_native:
        docs = [d for d in docs if d["format"].lower() not in VISUAL_FORMATS]
    if only_visual:
        docs = [d for d in docs if d["format"].lower() in VISUAL_FORMATS]
    return docs


def _build_one(doc: dict[str, Any], unpacked: Path, args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, Any]]:
    fmt = doc["format"].lower()
    src = unpacked / doc["file"]
    if fmt in VISUAL_FORMATS:
        if args.profile != "local":
            snap = synthesize_visual_with_provider(
                doc,
                src,
                profile_id=args.profile,
                model=args.model,
                tools_config_path=args.tools_config,
                exclude_model_families=frozenset(args.exclude_family or ()),
                cache_dir=args.cache_dir,
                timeout_s=args.timeout,
                page_workers=args.page_workers,
            )
        else:
            snap = synthesize_visual_local(doc, src)
    else:
        snap = synthesize_native_snapshot(doc, src, worker_bin=args.worker_bin)
    return doc, snap


def cmd_build(args: argparse.Namespace) -> int:
    unpacked = prepare()
    docs = _load_docs(args.codes, only_native=args.only_native, only_visual=args.only_visual)
    out_dir: Path = args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    status_counts: Counter[str] = Counter()
    total_bytes = 0
    errors: list[str] = []
    workers = max(1, int(args.workers))
    revisions: dict[str, str | None] = {}

    def _record(idx: int, doc: dict[str, Any], snap: dict[str, Any]) -> None:
        nonlocal total_bytes
        group, code = str(doc["group"]), doc["code"]
        path = out_dir / group / f"{code}.snapshot.json.gz"
        with archive_writer(out_dir):
            current = read_revision(path)[1] if path.exists() else None
            if current != revisions[code]:
                raise RevisionConflict("review_revision_changed")
            if snap["snapshot_id"] != code or snap["source_sha"] != doc["sha"]:
                raise RevisionConflict("review_source_changed")
            saved = save_snapshot(out_dir, snap, compressed=True, subdir=group)
            sz = saved.stat().st_size
        total_bytes += sz
        status_counts[effective_status(snap)] += 1
        print(
            f"[{idx}/{len(docs)}] {doc['code']:24s} {doc['format'].lower():5s} "
            f"status={snap['status']:13s} pages={len(snap['pages']):3d} gz={sz:8d} B",
            flush=True,
        )

    filtered_docs: list[dict[str, Any]] = []
    for idx, doc in enumerate(docs, 1):
        existing_path = out_dir / str(doc["group"]) / f"{doc['code']}.snapshot.json.gz"
        revisions[doc["code"]] = None
        if existing_path.is_file():
            existing, revisions[doc["code"]] = read_revision(existing_path)
            validate_snapshot(existing)
            if (
                not args.force_overwrite_gold
                and existing.get("status") == "gold_verified"
                and (existing.get("provenance") or {}).get("human_verified") is True
            ):
                status_counts[effective_status(existing)] += 1
                print(
                    f"[{idx}/{len(docs)}] {doc['code']:24s} {doc['format'].lower():5s} "
                    "SKIP (archived decision preserved)",
                    flush=True,
                )
                continue
        filtered_docs.append(doc)
    docs = filtered_docs

    if workers == 1 or len(docs) <= 1:
        for i, doc in enumerate(docs, 1):
            try:
                _, snap = _build_one(doc, unpacked, args)
                _record(i, doc, snap)
            except Exception as exc:
                errors.append(f"{doc['code']}: {type(exc).__name__}: {exc}")
                print(f"[{i}/{len(docs)}] {doc['code']:24s} {doc['format'].lower():5s} ERROR: {type(exc).__name__}: {exc}", flush=True)
    else:
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(_build_one, doc, unpacked, args): doc for doc in docs}
            for fut in as_completed(futs):
                done += 1
                doc = futs[fut]
                try:
                    _, snap = fut.result()
                    _record(done, doc, snap)
                except Exception as exc:
                    errors.append(f"{doc['code']}: {type(exc).__name__}: {exc}")
                    print(f"[{done}/{len(docs)}] {doc['code']:24s} {doc['format'].lower():5s} ERROR: {type(exc).__name__}: {exc}", flush=True)

    with archive_writer(out_dir):
        manifest = write_sha256sums(out_dir, recursive=True)
    print(f"Summary: saved={len(docs) - len(errors)}/{len(docs)} total_gz={total_bytes} B statuses={dict(status_counts)} manifest={manifest}")
    if errors:
        print("Errors:")
        for e in errors:
            print(f"  - {e}")
        return 1
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    index, _ = scan(ARCHIVE, True)
    meta = next((r for r in documents(index) if r["code"] == args.code), None)
    if meta is None:
        print(f"Unknown document code: {args.code}")
        return 1
    group = str(meta["group"])
    snap_path = args.out / group / f"{args.code}.snapshot.json.gz"
    with archive_writer(args.out):
        snap, revision = read_revision(snap_path)
        if snap["source_sha"] != meta["sha"] or snap["family_id"] != meta["family"] or snap["cohort"] != "validation":
            print("Snapshot provenance does not match the archive index.")
            return 1
        check_sha = args.review_scope == ReviewScope.INDIVIDUAL or args.snapshot_sha is not None
        if check_sha and args.snapshot_sha != revision[1:-1]:
            print("Supply --snapshot-sha for the exact compressed snapshot you reviewed.")
            return 1
        approved = approve_snapshot(
            snap,
            reviewer=args.reviewer,
            review_scope=args.review_scope,
            notes=args.notes or "",
            allow_with_discrepancies=args.allow_with_discrepancies,
        )
        save_snapshot(args.out, approved, compressed=True, subdir=group, update_manifest=True)
    print(f"Recorded {args.review_scope} review of {args.code} -> {approved['status']}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    out_dir: Path = args.out
    index, _ = scan(ARCHIVE, True)
    expected = {r["code"]: r for r in documents(index)}
    snaps = load_archive(out_dir, recursive=True)
    splits = validate_family_splits(snaps)
    by_id = {s["snapshot_id"]: s for s in snaps}

    missing = sorted(set(expected) - set(by_id))
    extra = sorted(set(by_id) - set(expected))
    mismatches: list[str] = []
    status_counts: Counter[str] = Counter()
    reviews = review_report(snaps, recheck_per_scope=args.recheck_per_scope)
    human_approved = reviews["gold_approved"]
    for code, meta in sorted(expected.items()):
        snap = by_id.get(code)
        if snap is None:
            continue
        status_counts[effective_status(snap)] += 1
        if snap["source_sha"] != meta["sha"]:
            mismatches.append(f"{code}: source_sha mismatch")
        if snap["family_id"] != meta["family"]:
            mismatches.append(f"{code}: family_id mismatch")
        if snap["cohort"] != "validation":
            mismatches.append(f"{code}: cohort={snap['cohort']!r} != 'validation'")

    print(
        f"Verify: snapshots={len(snaps)} expected={len(expected)} splits={splits} "
        f"statuses={dict(status_counts)} human_approved={human_approved} "
        f"missing={len(missing)} extra={len(extra)} mismatches={len(mismatches)}"
    )
    print(json.dumps(reviews, sort_keys=True))
    if missing or extra or mismatches:
        if missing:
            print("Missing:", missing[:20])
        if extra:
            print("Extra:", extra[:20])
        if mismatches:
            print("Mismatches:", mismatches[:20])
        return 1
    return 0


def _audit_one_doc(args: tuple[dict[str, Any], str, str, dict[str, Any], str | None, int]) -> dict[str, Any]:
    doc, src_str, worker_bin_str, ref, dump_dir_str, page_workers = args
    code = doc["code"]
    fmt = doc["format"].lower()
    src = Path(src_str)
    worker_bin = Path(worker_bin_str)
    t0 = time.monotonic()
    native_gaps: list[str] = []
    if fmt in VISUAL_FORMATS:
        actual = synthesize_visual_local(doc, src, page_workers=page_workers)
        native_gaps = [d["reason"] for d in actual["provenance"].get("discrepancies", [])]
    else:
        raw_res = read_native_document(src.read_bytes(), worker_bin=worker_bin) if fmt != "zip" else None
        if raw_res is not None:
            native_gaps = [f"{g['part']}:{g['reason']}" for g in raw_res["gaps"]]
        actual = synthesize_native_snapshot(doc, src, worker_bin=worker_bin, native_result=raw_res)

    rep = TwoLevelComparator().compare(ref, actual)
    elapsed_s = round(time.monotonic() - t0, 2)
    veto_counts = {k: len(v) for k, v in rep.veto_vector.items() if v}

    manifest_entry: dict[str, Any] | None = None
    if dump_dir_str is not None and fmt in VISUAL_FORMATS:
        manifest_entry = write_visual_dump_entry(
            Path(dump_dir_str), code=code, fmt=fmt, ref=ref, actual=actual,
            rep=rep, native_gaps=native_gaps, elapsed_s=elapsed_s,
        )

    return {
        "row": {
            "code": code,
            "format": fmt,
            "ref_status": effective_status(ref),
            "passed": rep.passed,
            "matched": rep.matched,
            "missing_blocks": len(rep.missing_blocks),
            "extra_blocks": len(rep.extra_blocks),
            "critical_mismatches": len(rep.critical_mismatches),
            "topology_diffs": len(rep.topology_diffs),
            "unresolved_gray_zone": len(rep.unresolved_gray_zone),
            "reading_order_violations": len(rep.reading_order_violations),
            "veto": veto_counts,
            "native_gaps": native_gaps,
            "diagnostics": rep.diagnostics,
            "seconds": elapsed_s,
        },
        "solver_counts": dict(
            Counter(
                str(b.get("solver") or "")
                for pg in actual.get("pages") or ()
                for b in pg.get("blocks") or ()
                if b.get("solver")
            )
        ),
        "manifest_entry": manifest_entry,
    }


def cmd_audit(args: argparse.Namespace) -> int:
    t_start = time.monotonic()
    unpacked = prepare()
    docs = _load_docs(args.codes, only_native=args.only_native, only_visual=args.only_visual)
    snaps = {s["snapshot_id"]: s for s in load_archive(args.out, recursive=True)}
    workers = max(1, int(args.workers))
    dump_dir_str = str(args.dump_dir) if args.dump_dir is not None else None
    rows: list[dict[str, Any]] = []
    manifest_docs: list[dict[str, Any]] = []
    tasks: list[tuple[dict[str, Any], str, str, dict[str, Any], str | None, int]] = []
    for doc in docs:
        code = doc["code"]
        ref = snaps.get(code)
        if ref is None:
            rows.append({"code": code, "format": doc["format"].lower(), "passed": False, "error": "missing_snapshot"})
            continue
        pw = int(args.page_workers) if args.page_workers else (4 if workers <= 1 else 1)
        tasks.append((doc, str(unpacked / doc["file"]), str(args.worker_bin), ref, dump_dir_str, max(1, pw)))

    if workers == 1 or len(tasks) <= 1:
        # Single-doc mode can safely parallelize pages across workers.
        if len(tasks) == 1 and workers > 1 and tasks[0][0]["format"].lower() in VISUAL_FORMATS:
            doc, src_s, wb_s, ref, dd_s, _pw = tasks[0]
            results = [_audit_one_doc((doc, src_s, wb_s, ref, dd_s, min(12, workers)))]
        else:
            results = [_audit_one_doc(t) for t in tasks]
    else:
        # Dispatch pages of multi-page PDFs inside doc workers when enough CPU headroom exists.
        adj_tasks: list[tuple[dict[str, Any], str, str, dict[str, Any], str | None, int]] = []
        for doc, src_s, wb_s, ref, dd_s, pw_cur in tasks:
            if doc["format"].lower() in VISUAL_FORMATS:
                n_pg = len(ref.get("pages") or ())
                pw = min(4, n_pg) if n_pg >= 2 else 1
            else:
                pw = pw_cur
            adj_tasks.append((doc, src_s, wb_s, ref, dd_s, pw))
        tasks = adj_tasks
        with ProcessPoolExecutor(max_workers=min(workers, len(tasks))) as pool:
            results = list(pool.map(_audit_one_doc, tasks))

    order = {d["code"]: idx for idx, d in enumerate(docs)}
    fmt_stats: dict[str, Counter[str]] = {}
    for item in results:
        r = item["row"]
        rows.append(r)
        if item.get("manifest_entry") is not None:
            manifest_docs.append(item["manifest_entry"])
        fmt = r["format"]
        bucket = fmt_stats.setdefault(fmt, Counter())
        bucket["total"] += 1
        bucket["passed" if r.get("passed") else "failed"] += 1
        bucket["missing_blocks"] += int(r.get("missing_blocks", 0))
        bucket["critical_mismatches"] += int(r.get("critical_mismatches", 0))
        bucket["topology_diffs"] += int(r.get("topology_diffs", 0))
        bucket["native_gaps"] += len(r.get("native_gaps") or ())
    rows.sort(key=lambda r: order.get(r["code"], 9999))
    elapsed_s = round(time.monotonic() - t_start, 2)

    passed = sum(1 for r in rows if r.get("passed"))
    summary = {
        "total": len(rows),
        "passed": passed,
        "failed": len(rows) - passed,
        "elapsed_s": elapsed_s,
        "workers": workers,
        "by_format": {k: dict(v) for k, v in sorted(fmt_stats.items())},
        "rows": rows,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if dump_dir_str is not None:
        write_visual_manifest(
            Path(dump_dir_str), elapsed_s=elapsed_s, passed=passed,
            total=len(rows), manifest_docs=manifest_docs,
        )
    print(f"Audit: passed={passed}/{len(rows)} elapsed={elapsed_s:.1f}s workers={workers} report={args.report}")
    for fmt, cnt in sorted(fmt_stats.items()):
        print(f"  {fmt:5s}: passed={cnt['passed']}/{cnt['total']} missing={cnt['missing_blocks']} crit={cnt['critical_mismatches']} topo={cnt['topology_diffs']} gaps={cnt['native_gaps']}")
    visual_rows = [r for r in rows if r.get("format") in VISUAL_FORMATS and "diagnostics" in r]
    if visual_rows:
        print("Per-document visual metrics:")
        print("  code                     pass   match miss extra crit topo   iou  teds   cdm  gaps")
        for r in visual_rows:
            diag = r.get("diagnostics") or {}
            iou = float(diag.get("page_set_iou") or 0.0)
            teds = float(diag.get("teds_struct") or 0.0)
            cdm = float(diag.get("cdm") or 0.0)
            gaps_str = ",".join(dict.fromkeys(r.get("native_gaps") or ())) or "-"
            print(
                f"  {r['code']:24s} {'PASS' if r.get('passed') else 'FAIL':4s} "
                f"{int(r.get('matched', 0)):5d} {int(r.get('missing_blocks', 0)):4d} "
                f"{int(r.get('extra_blocks', 0)):5d} {int(r.get('critical_mismatches', 0)):4d} "
                f"{int(r.get('topology_diffs', 0)):4d} {iou:5.3f} {teds:5.2f} {cdm:5.3f}  {gaps_str}"
            )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_build = sub.add_parser("build", help="Build gzipped reference-snapshot/1 archive (always silver)")
    p_build.add_argument("--out", type=Path, default=SNAPSHOTS_DIR)
    p_build.add_argument("--worker-bin", type=Path, default=DEFAULT_WORKER_BIN)
    p_build.add_argument("--codes", nargs="*", default=None)
    p_build.add_argument("--only-native", action="store_true")
    p_build.add_argument("--only-visual", action="store_true")
    p_build.add_argument("--profile", default="local", help="local | auto | <tools-config/2 profile id>")
    p_build.add_argument("--tools-config", type=Path, default=None)
    p_build.add_argument("--exclude-family", action="append", default=None)
    p_build.add_argument("--cache-dir", type=Path, default=VISUAL_CACHE_DIR)
    p_build.add_argument("--model", default=None)
    p_build.add_argument("--timeout", type=int, default=240)
    p_build.add_argument("--workers", type=int, default=1)
    p_build.add_argument("--page-workers", type=int, default=4)
    p_build.add_argument("--force-overwrite-gold", action="store_true")
    p_build.set_defaults(func=cmd_build)

    p_approve = sub.add_parser("approve", help="Record human review. Only individual sign-off promotes to gold.")
    p_approve.add_argument("code")
    p_approve.add_argument("--out", type=Path, default=SNAPSHOTS_DIR)
    p_approve.add_argument("--reviewer", required=True)
    p_approve.add_argument("--snapshot-sha", help="SHA-256 of the reviewed .snapshot.json.gz, required for individual review")
    p_approve.add_argument("--review-scope", choices=list(ReviewScope), default=ReviewScope.UNSPECIFIED)
    p_approve.add_argument("--notes", default="")
    p_approve.add_argument("--allow-with-discrepancies", action="store_true")
    p_approve.set_defaults(func=cmd_approve)

    p_verify = sub.add_parser("verify", help="Verify snapshot archive integrity and coverage")
    p_verify.add_argument("--out", type=Path, default=SNAPSHOTS_DIR)
    p_verify.add_argument("--recheck-per-scope", type=int, default=0, help="Local sample size per approval scope")
    p_verify.set_defaults(func=cmd_verify)

    p_audit = sub.add_parser("audit", help="Compare live local synthesis against snapshots")
    p_audit.add_argument("--out", type=Path, default=SNAPSHOTS_DIR)
    p_audit.add_argument("--worker-bin", type=Path, default=DEFAULT_WORKER_BIN)
    p_audit.add_argument("--report", type=Path, default=AUDIT_REPORT)
    p_audit.add_argument("--codes", nargs="*", default=None)
    p_audit.add_argument("--only-native", action="store_true")
    p_audit.add_argument("--only-visual", action="store_true")
    p_audit.add_argument("--workers", type=int, default=1)
    p_audit.add_argument("--page-workers", type=int, default=0)
    p_audit.add_argument("--dump-dir", type=Path, default=None)
    p_audit.set_defaults(func=cmd_audit)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
