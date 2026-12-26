"""CLI to build, audit, approve, and verify the 71-document corpus reference-snapshot/1 archive."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import time
from typing import Any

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
    approve_snapshot,
    load_archive,
    load_snapshot,
    save_snapshot,
    validate_family_splits,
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

    def _record(idx: int, doc: dict[str, Any], snap: dict[str, Any]) -> None:
        nonlocal total_bytes
        saved = save_snapshot(out_dir, snap, compressed=True, subdir=str(doc["group"]), update_manifest=False)
        sz = saved.stat().st_size
        total_bytes += sz
        status_counts[snap["status"]] += 1
        print(
            f"[{idx}/{len(docs)}] {doc['code']:24s} {doc['format'].lower():5s} "
            f"status={snap['status']:13s} pages={len(snap['pages']):3d} gz={sz:8d} B",
            flush=True,
        )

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
    snap = load_snapshot(snap_path)
    approved = approve_snapshot(
        snap,
        reviewer=args.reviewer,
        notes=args.notes or "",
        allow_with_discrepancies=args.allow_with_discrepancies,
    )
    save_snapshot(args.out, approved, compressed=True, subdir=group, update_manifest=True)
    print(f"Approved {args.code} -> gold_verified by {args.reviewer}")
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
    human_approved = 0
    for code, meta in sorted(expected.items()):
        snap = by_id.get(code)
        if snap is None:
            continue
        status_counts[snap["status"]] += 1
        if snap["status"] == "gold_verified" and (snap.get("provenance") or {}).get("human_verified") is True:
            human_approved += 1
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
        dump_root = Path(dump_dir_str)
        dumps_dir = dump_root / "dumps"
        dumps_dir.mkdir(parents=True, exist_ok=True)
        loc_p = dumps_dir / f"{code}_local.json"
        ref_p = dumps_dir / f"{code}_ref.json"
        dif_p = dumps_dir / f"{code}_diff.json"
        loc_p.write_text(json.dumps(actual, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        ref_p.write_text(json.dumps(ref, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        diff_doc = {
            "code": code,
            "passed": rep.passed,
            "matched": rep.matched,
            "missing_blocks": rep.missing_blocks,
            "extra_blocks": rep.extra_blocks,
            "critical_mismatches": rep.critical_mismatches,
            "topology_diffs": rep.topology_diffs,
            "diagnostics": rep.diagnostics,
            "native_gaps": native_gaps,
        }
        dif_p.write_text(json.dumps(diff_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pages_dir = ROOT / "target/reports/visual-critic/iter1/pages"
        page_imgs = [
            str(pages_dir / f"{code}_p{pg['page']}.png")
            for pg in actual.get("pages") or ()
            if (pages_dir / f"{code}_p{pg['page']}.png").is_file()
        ]
        tbls = [
            f"p{pg['page']}:{b['table']['rows']}x{b['table']['cols']}({len(b['table']['cells'])})"
            for pg in actual.get("pages") or ()
            for b in pg.get("blocks") or ()
            if b.get("role") == "table" and isinstance(b.get("table"), dict)
        ]
        manifest_entry = {
            "code": code,
            "format": fmt,
            "pages": page_imgs,
            "page_count": len(actual.get("pages") or ()),
            "ref_json": str(ref_p),
            "local_json": str(loc_p),
            "diff_json": str(dif_p),
            "seconds": elapsed_s,
            "passed": rep.passed,
            "matched": rep.matched,
            "missing": len(rep.missing_blocks),
            "extra": len(rep.extra_blocks),
            "crit": len(rep.critical_mismatches),
            "topo": len(rep.topology_diffs),
            "iou": rep.diagnostics.get("page_set_iou"),
            "teds": rep.diagnostics.get("teds_struct"),
            "cdm": rep.diagnostics.get("cdm"),
            "native_gaps": native_gaps,
            "tables": tbls,
        }

    return {
        "row": {
            "code": code,
            "format": fmt,
            "ref_status": ref["status"],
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
        if all(t[0]["format"].lower() in VISUAL_FORMATS for t in tasks):
            adj_tasks: list[tuple[dict[str, Any], str, str, dict[str, Any], str | None, int]] = []
            for doc, src_s, wb_s, ref, dd_s, _pw in tasks:
                n_pg = len(ref.get("pages") or ())
                pw = min(4, n_pg) if n_pg >= 6 else 1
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
        manifest_docs.sort(key=lambda m: m["code"])
        dump_root = Path(dump_dir_str)
        dump_root.mkdir(parents=True, exist_ok=True)
        (dump_root / "manifest.json").write_text(
            json.dumps(
                {
                    "elapsed_s": elapsed_s,
                    "out_root": str(dump_root),
                    "audit_passed": f"{passed}/{len(rows)}",
                    "visual_docs": manifest_docs,
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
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
    p_build.set_defaults(func=cmd_build)

    p_approve = sub.add_parser("approve", help="Explicit human approval: silver -> gold_verified")
    p_approve.add_argument("code")
    p_approve.add_argument("--out", type=Path, default=SNAPSHOTS_DIR)
    p_approve.add_argument("--reviewer", required=True)
    p_approve.add_argument("--notes", default="")
    p_approve.add_argument("--allow-with-discrepancies", action="store_true")
    p_approve.set_defaults(func=cmd_approve)

    p_verify = sub.add_parser("verify", help="Verify snapshot archive integrity and coverage")
    p_verify.add_argument("--out", type=Path, default=SNAPSHOTS_DIR)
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
