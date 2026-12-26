"""Declarative benchmark matrix runner (local_ocr x agent_profile) gated on gold_verified snapshots."""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
import json
from pathlib import Path
import shutil
from typing import Any

from adapters.ocr.cascade.cascade import CascadePolicy, CascadeRouter
from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor
from adapters.ocr.engines import local, worker
from adapters.ocr.engines.paddle_runner import PaddleOcrV6Runner
from adapters.ocr.engines.tools_config import ToolsConfig
from adapters.providers import AgentFacade, MediaArtifact, SelectionPolicy
from benchmarks.corpus.core import ARCHIVE, ROOT, documents, prepare, scan
from benchmarks.corpus.snapshot_visual import _build_pdf_requests, synthesize_visual_local
from benchmarks.corpus.snapshot_visual_blocks import assemble_pdf_page_blocks
from benchmarks.corpus.snapshot_visual_provider import _crop_dims_mpt
from tools.eval.comparator import TwoLevelComparator
from tools.eval.snapshots import filter_approved_gold, load_archive, validate_family_splits

DEFAULT_TOOLS_CONFIG = ROOT / "deploy/tools.example.json"
DEFAULT_SNAPSHOTS = ROOT / "corpus/snapshots"
DEFAULT_OUT = ROOT / "target/reports/ocr-matrix.json"


def inspect_gold_gate(snapshots_dir: Path = DEFAULT_SNAPSHOTS) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Audit snapshot archive strictly via filter_approved_gold() and validate_family_splits()."""
    if not snapshots_dir.is_dir():
        return [], {
            "total_snapshots": 0,
            "gold_approved": 0,
            "silver": 0,
            "disputed": 0,
            "cohort_isolation_ok": False,
            "eligible_for_formal_eval": False,
        }
    all_snaps = load_archive(snapshots_dir, recursive=True)
    splits = validate_family_splits(all_snaps)
    approved = filter_approved_gold(all_snaps)
    counts = Counter(str(s.get("status") or "silver") for s in all_snaps)
    return approved, {
        "total_snapshots": len(all_snaps),
        "gold_approved": len(approved),
        "silver": counts["silver"],
        "disputed": counts["disputed"],
        "splits": splits,
        "cohort_isolation_ok": True,
        "eligible_for_formal_eval": len(approved) > 0,
    }


def _probe_local_engines() -> dict[str, dict[str, Any]]:
    tess_ok = False
    tess_err = None
    try:
        local.verify()
        tess_ok = True
    except Exception as exc:
        tess_err = f"{type(exc).__name__}:{exc}"
    paddle_info = PaddleOcrV6Runner().backend_info
    tess_entry: dict[str, Any] = {
        "available": tess_ok,
        "fallback_fixed": True,
        "profile": "tesseract-best",
        "system_tesseract": shutil.which("tesseract") is not None,
        "error": tess_err,
    }
    if tess_ok:
        tess_entry["binary"] = str(worker.TESS / "bin/tesseract")
        tess_entry["sandbox"] = "bwrap"
    return {
        "tesseract": tess_entry,
        "paddle": {
            "available": paddle_info.runtime_installed,
            "onnxruntime_installed": paddle_info.runtime_installed,
            "backend": paddle_info.backend,
            "precision": paddle_info.precision,
            "fallback_fixed": False,
        },
    }


def build_matrix_plan(
    tools_config_path: Path = DEFAULT_TOOLS_CONFIG,
) -> list[dict[str, Any]]:
    """Expand tools-config/2 benchmark_matrix into concrete audited combination specs."""
    cfg = ToolsConfig.from_file(tools_config_path)
    bundle = cfg.agent_bundle
    if bundle is None:
        raise ValueError("tools_config_missing_agent_bundle")
    facade = AgentFacade(bundle)
    plan: list[dict[str, Any]] = []
    for combo in bundle.benchmark_matrix:
        prof = bundle.profiles.get(combo.agent_profile)
        if prof is None:
            plan.append({**combo.to_dict(), "status": "unknown_profile"})
            continue
        dummy = MediaArtifact(artifact_id="matrix-probe", address={"combo": combo.combo_id}, packing_mode="cell")
        decision = facade.select(combo.task_id, dummy, SelectionPolicy(preferred_profile=prof.profile_id))
        plan.append(
            {
                **combo.to_dict(),
                "driver": prof.driver,
                "model": prof.model,
                "model_family": prof.model_family,
                "effort": prof.effort,
                "privacy_tier": prof.privacy_tier,
                "cost_tier": prof.cost_tier,
                "enabled": prof.enabled,
                "eligible": decision.ok,
                "failure_status": decision.failure_status,
                "rejections": [list(r) for r in decision.rejections],
            }
        )
    return plan


def _summarize_disputed_tail(
    source_path: Path,
    *,
    router: CascadeRouter,
    policy: CascadePolicy,
    doc_code: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run local.observe() + CascadeRouter to identify only disputed Blind-First targets."""
    reqs = _build_pdf_requests(source_path)
    total_targets = 0
    local_resolved = 0
    disputed_candidates: list[str] = []
    pages_out: list[dict[str, Any]] = []
    votes: list[int] = []
    for req in reqs:
        consensus = max(set(votes), key=votes.count) if votes else None
        cur_req = dict(req)
        if consensus is not None:
            cur_req["volume_consensus_cw"] = consensus
        rows = local.observe(source_path, cur_req)
        region = rows[0] if rows else {}
        prep_prof = (region.get("profiles") or {}).get("prepared") or {}
        corr = prep_prof.get("correction")
        if corr in (0, 90, 180, 270):
            votes.append(int(corr) % 360)
        w_mpt, h_mpt = _crop_dims_mpt(region.get("crop"), region.get("unit", "1"))
        rot = int(region.get("rotate") or 0) % 360
        if rot in (90, 270):
            w_mpt, h_mpt = h_mpt, w_mpt
        blocks = assemble_pdf_page_blocks(rows, page_no=int(req["page"]), w_mpt=w_mpt, h_mpt=h_mpt)
        pages_out.append({"page": int(req["page"]), "width_mpt": w_mpt, "height_mpt": h_mpt, "rotation": rot, "blocks": blocks})
        rep = router.route_page(rows, policy=policy, address_base={"code": doc_code, "page": int(req["page"])})
        for dec in rep.decisions:
            total_targets += 1
            if dec.action in ("escalate_agent", "gap"):
                disputed_candidates.append(f"p{req['page']}:{dec.target_id}")
            else:
                local_resolved += 1
    return (
        {
            "total_targets": total_targets,
            "local_resolved": local_resolved,
            "disputed_tail_count": len(disputed_candidates),
            "blind_first_candidates": disputed_candidates[:20],
        },
        pages_out,
    )


def run_comparative_eval(
    plan: list[dict[str, Any]],
    *,
    tools_config_path: Path,
    snapshots_dir: Path,
    gold_only: bool,
    allow_silver_preview: bool,
    codes: Sequence[str] | None,
    max_calls: int,
) -> list[dict[str, Any]]:
    """Run reproducible local-OCR vs agent-profile comparison on selected PDF documents."""
    approved, _ = inspect_gold_gate(snapshots_dir)
    if gold_only and not allow_silver_preview:
        ref_by_id = {s["snapshot_id"]: s for s in approved}
        if not ref_by_id:
            raise ValueError("formal_eval_requires_human_approved_gold")
    else:
        ref_by_id = {s["snapshot_id"]: s for s in load_archive(snapshots_dir, recursive=True)}

    index, _ = scan(ARCHIVE, True)
    unpacked = prepare()
    wanted = set(codes) if codes else None
    pdf_docs = [
        d
        for d in documents(index)
        if d["format"].lower() == "pdf"
        and d["code"] in ref_by_id
        and (wanted is None or d["code"] in wanted)
    ]
    cfg = ToolsConfig.from_file(tools_config_path)
    assert cfg.agent_bundle is not None
    _executor, _registry, base_policy = HybridCascadeExecutor.from_tools_config(cfg)
    router = CascadeRouter()
    cmp = TwoLevelComparator()
    local_metrics: dict[str, dict[str, Any]] = {}
    for doc in pdf_docs:
        src = unpacked / doc["file"]
        ref = ref_by_id[doc["code"]]
        tail, pages = _summarize_disputed_tail(src, router=router, policy=base_policy, doc_code=doc["code"])
        actual = {
            "schema": "reference-snapshot/1",
            "snapshot_id": doc["code"],
            "source_sha": doc["sha"],
            "family_id": str(doc["family"]),
            "cohort": "validation",
            "status": "silver",
            "provenance": {"generator": "local-ocr/1", "model": "tesseract-best", "reviewer": None, "discrepancies": []},
            "pages": pages,
        }
        rep = cmp.compare(ref, actual)
        gaps = sorted({b["text"] for pg in pages for b in pg["blocks"] if b.get("value_state") == "gap"})
        local_metrics[doc["code"]] = {
            "passed": rep.passed,
            "matched": rep.matched,
            "missing_blocks": len(rep.missing_blocks),
            "extra_blocks": len(rep.extra_blocks),
            "critical_mismatches": len(rep.critical_mismatches),
            "topology_diffs": len(rep.topology_diffs),
            "page_set_iou": rep.diagnostics.get("page_set_iou"),
            "teds_struct": rep.diagnostics.get("teds_struct"),
            "cdm": rep.diagnostics.get("cdm"),
            "native_gaps": gaps,
            "disputed_tail": tail,
        }

    results: list[dict[str, Any]] = []
    for row in plan:
        entry = dict(row)
        entry["local_baseline"] = local_metrics
        pid = str(row["agent_profile"])
        prof = cfg.agent_bundle.profiles.get(pid)
        if prof is None or not prof.enabled or not cfg.agent_grant:
            entry["agent_probe"] = {
                "executed": False,
                "reason": "profile_or_grant_disabled",
                "blind_first_only": True,
                "disputed_tail_total": sum(m["disputed_tail"]["disputed_tail_count"] for m in local_metrics.values()),
            }
            results.append(entry)
            continue
        bundle = replace(cfg.agent_bundle, profiles={**cfg.agent_bundle.profiles, pid: replace(prof, max_calls_per_run=max(1, max_calls))})
        facade = AgentFacade(bundle, pdf_rasterizer=worker.rasterize)
        calls_ok = 0
        calls_total = 0
        latencies_ms: list[int] = []
        for doc in pdf_docs:
            if calls_total >= max_calls:
                break
            tail_info = local_metrics[doc["code"]]["disputed_tail"]
            if tail_info["disputed_tail_count"] == 0:
                continue
            src = unpacked / doc["file"]
            art = MediaArtifact.from_pdf_page(src, page_no=1, address={"code": doc["code"], "page": 1, "tail": tail_info["blind_first_candidates"][:4]})
            resp = facade.execute(
                "visual_page_extract",
                art,
                variables={"doc_code": doc["code"], "page_no": 1, "total_pages": 1},
                constraints=SelectionPolicy(preferred_profile=pid),
            )
            calls_total += 1
            if resp.ok:
                calls_ok += 1
            if resp.provenance is not None:
                latencies_ms.append(int(resp.provenance.latency_ms))
        entry["agent_probe"] = {
            "executed": True,
            "blind_first_only": True,
            "calls_total": calls_total,
            "calls_ok": calls_ok,
            "latencies_ms": latencies_ms,
        }
        results.append(entry)
    return results


def render_matrix_markdown(payload: dict[str, Any]) -> str:
    gate = payload.get("gold_gate") or {}
    mode_lbl = "non_promotable_silver_preview" if payload.get("non_promotable_silver_preview") else "gold_only"
    lines = [
        "# Матрица комбинаций OCR × агент-профиль",
        "",
        f"- Режим отбора эталонов: `{mode_lbl}`",
        f"- Подтверждённые человеком `gold_verified`: `{gate.get('gold_approved', 0)}/{gate.get('total_snapshots', 0)}` (formal eval ready: `{gate.get('eligible_for_formal_eval', False)}`)",
        "- Фиксированный фолбэк: `tesseract-best`",
        "",
        "| Комбинация | Локальный OCR | Профиль | Драйвер | Модель | Семейство | Effort | Статус |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in payload.get("combinations") or ():
        status = "ready" if row.get("eligible") else str(row.get("failure_status") or row.get("status") or "disabled")
        lines.append(
            f"| `{row['id']}` | `{row['local_ocr']}` | `{row['agent_profile']}` | "
            f"`{row.get('driver', '-')}` | `{row.get('model', '-')}` | "
            f"`{row.get('model_family', '-')}` | `{row.get('effort') or '-'}` | `{status}` |"
        )
    combos = payload.get("combinations") or ()
    sample_local = next((c.get("local_baseline") for c in combos if c.get("local_baseline")), None)
    if sample_local:
        lines.extend([
            "",
            "## Локальная базовая линия и спорный хвост (`Blind-First`)",
            "",
            "| Документ | Итог | Matched | Miss | Extra | Crit | Topo | IoU | TEDS | CDM | Спорный хвост |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for code, m in sorted(sample_local.items()):
            tail = m.get("disputed_tail") or {}
            lines.append(
                f"| `{code}` | `{'PASS' if m.get('passed') else 'FAIL'}` | {m.get('matched', 0)} | "
                f"{m.get('missing_blocks', 0)} | {m.get('extra_blocks', 0)} | "
                f"{m.get('critical_mismatches', 0)} | {m.get('topology_diffs', 0)} | "
                f"{float(m.get('page_set_iou') or 0.0):.3f} | {float(m.get('teds_struct') or 0.0):.2f} | "
                f"{float(m.get('cdm') or 0.0):.3f} | {tail.get('disputed_tail_count', 0)}/{tail.get('total_targets', 0)} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools-config", type=Path, default=DEFAULT_TOOLS_CONFIG)
    parser.add_argument("--snapshots", type=Path, default=DEFAULT_SNAPSHOTS)
    parser.add_argument("--gold-only", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--allow-silver-preview", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Validate matrix plan without calling agents")
    parser.add_argument("--run-eval", action="store_true", help="Run reproducible comparative benchmark")
    parser.add_argument("--codes", nargs="*", default=None)
    parser.add_argument("--max-calls", type=int, default=4)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    _approved, gold_gate = inspect_gold_gate(args.snapshots)
    plan = build_matrix_plan(args.tools_config)
    non_promotable = bool(args.allow_silver_preview and not gold_gate["eligible_for_formal_eval"])

    if args.run_eval:
        if args.gold_only and not args.allow_silver_preview and not gold_gate["eligible_for_formal_eval"]:
            print("Matrix formal eval blocked: 0 human-approved gold_verified snapshots.")
            return 2
        plan = run_comparative_eval(
            plan,
            tools_config_path=args.tools_config,
            snapshots_dir=args.snapshots,
            gold_only=bool(args.gold_only),
            allow_silver_preview=bool(args.allow_silver_preview),
            codes=args.codes,
            max_calls=max(1, int(args.max_calls)),
        )

    payload = {
        "schema": "ocr-matrix/1",
        "tools_config": str(args.tools_config),
        "dry_run": bool(args.dry_run or not args.run_eval),
        "gold_only": bool(args.gold_only),
        "non_promotable_silver_preview": non_promotable,
        "gold_gate": gold_gate,
        "local_engines": _probe_local_engines(),
        "combinations": plan,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path = args.out.with_suffix(".md")
    md_path.write_text(render_matrix_markdown(payload), encoding="utf-8")
    print(f"Matrix: {len(plan)} combinations (gold={gold_gate['gold_approved']}/{gold_gate['total_snapshots']}) -> {args.out}")
    for row in plan:
        st = "ready" if row.get("eligible") else (row.get("failure_status") or row.get("status"))
        print(f"  {row['id']:28s} {row['local_ocr']:10s} + {row['agent_profile']:12s} ({row.get('model','-')}) [{st}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
