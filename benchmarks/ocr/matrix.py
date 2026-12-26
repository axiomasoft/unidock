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

from adapters.ocr.engines import local, worker
from adapters.ocr.engines.paddle_runner import PaddleOcrV6Runner
from adapters.ocr.engines.tools_config import ToolsConfig
from adapters.providers import AgentFacade, MediaArtifact, SelectionPolicy
from benchmarks.corpus.core import ARCHIVE, ROOT, documents, prepare, scan
from benchmarks.corpus.snapshot_visual import synthesize_visual_local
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
    cmp = TwoLevelComparator()
    local_metrics: dict[str, dict[str, Any]] = {}
    for doc in pdf_docs:
        src = unpacked / doc["file"]
        actual = synthesize_visual_local(doc, src)
        rep = cmp.compare(ref_by_id[doc["code"]], actual)
        local_metrics[doc["code"]] = {
            "passed": rep.passed,
            "matched": rep.matched,
            "missing_blocks": len(rep.missing_blocks),
            "extra_blocks": len(rep.extra_blocks),
            "page_set_iou": rep.diagnostics.get("page_set_iou"),
            "cdm": rep.diagnostics.get("cdm"),
        }

    cfg = ToolsConfig.from_file(tools_config_path)
    assert cfg.agent_bundle is not None
    results: list[dict[str, Any]] = []
    for row in plan:
        entry = dict(row)
        entry["local_baseline"] = local_metrics
        pid = str(row["agent_profile"])
        prof = cfg.agent_bundle.profiles.get(pid)
        if prof is None or not prof.enabled or not cfg.agent_grant:
            entry["agent_probe"] = {"executed": False, "reason": "profile_or_grant_disabled"}
            results.append(entry)
            continue
        bundle = replace(cfg.agent_bundle, profiles={**cfg.agent_bundle.profiles, pid: replace(prof, max_calls_per_run=max(1, max_calls))})
        facade = AgentFacade(bundle, pdf_rasterizer=worker.rasterize)
        calls_ok = 0
        calls_total = 0
        latencies_ms: list[int] = []
        for doc in pdf_docs[: max(1, max_calls)]:
            if calls_total >= max_calls:
                break
            src = unpacked / doc["file"]
            art = MediaArtifact.from_pdf_page(src, page_no=1, address={"code": doc["code"], "page": 1})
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
