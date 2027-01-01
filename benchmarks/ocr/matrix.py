"""Declarative benchmark matrix runner (local_ocr x agent_profile) gated on gold_verified snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

from adapters.common.reference_review import effective_status
from adapters.ocr.assembly.page_blocks import assemble_pdf_page_blocks
from adapters.ocr.assembly.volume_consensus import compute_volume_consensus
from adapters.ocr.cascade.cascade import CascadeRouter
from adapters.ocr.cascade.hybrid_runner import HybridCascadeExecutor
from adapters.ocr.engines import worker
from adapters.ocr.engines.critic_v2 import MultiTaskCellCriticV2Model
from adapters.ocr.engines.paddle_onnx import discover_paddle_weights
from adapters.ocr.engines.paddle_runner import PaddleOcrV6Runner
from adapters.ocr.engines.registry import EngineRegistry, default_registry
from adapters.ocr.engines.tools_config import ToolsConfig
from adapters.ocr.service import local
from adapters.ocr.service.page_pipeline import build_pdf_requests, crop_dims_mpt, observe_page
from adapters.providers import AgentFacade, MediaArtifact, SelectionPolicy
from benchmarks.corpus.core import ARCHIVE, ROOT, documents, prepare, scan
from benchmarks.ocr.matrix_report import render_matrix_markdown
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
    counts = Counter(effective_status(s) for s in all_snaps)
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
    weights_layout = discover_paddle_weights()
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
            "available": bool(paddle_info.runtime_installed and weights_layout is not None),
            "onnxruntime_installed": paddle_info.runtime_installed,
            "backend": paddle_info.backend,
            "precision": paddle_info.precision,
            "fallback_fixed": False,
            "weights": weights_layout.to_probe_dict() if weights_layout is not None else None,
        },
    }


def _load_critic(critic_weights: Path | None) -> tuple[EngineRegistry | None, dict[str, Any]]:
    if critic_weights is None or not critic_weights.is_file():
        return None, {"weights_loaded": False, "weights_path": str(critic_weights) if critic_weights else None}
    raw = critic_weights.read_bytes()
    model = MultiTaskCellCriticV2Model.from_canonical_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    return default_registry(critic_model=model), {
        "weights_loaded": True,
        "weights_path": str(critic_weights),
        "weights_sha256": sha,
    }


def build_matrix_plan(tools_config_path: Path = DEFAULT_TOOLS_CONFIG) -> list[dict[str, Any]]:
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


def _observe_and_route_page(
    args: tuple[str, dict[str, Any], str, str, str | None, float, int | None],
) -> tuple[int, int | None, dict[str, Any], int, int, list[str], int]:
    src_str, req, doc_code, tools_cfg_str, critic_weights_str, threshold, consensus = args
    source_path = Path(src_str)
    cur_req = dict(req)
    if consensus is not None:
        cur_req["volume_consensus_cw"] = consensus
    obs = observe_page(source_path, cur_req, retain_rectified_rgb=True)
    rows = list(obs.records)
    region = rows[0] if rows else {}
    prep = (region.get("profiles") or {}).get("prepared") or {}
    corr = prep.get("correction")
    corr_int = int(corr) % 360 if corr in (0, 90, 180, 270) else None
    w_mpt, h_mpt = crop_dims_mpt(region.get("crop"), region.get("unit", "1"))
    rot = int(region.get("rotate") or 0) % 360
    if rot in (90, 270):
        w_mpt, h_mpt = h_mpt, w_mpt
    pno = int(req["page"])
    blocks = assemble_pdf_page_blocks(rows, page_no=pno, w_mpt=w_mpt, h_mpt=h_mpt)
    page_dict = {"page": pno, "width_mpt": w_mpt, "height_mpt": h_mpt, "rotation": rot, "blocks": blocks}
    cfg = ToolsConfig.from_file(Path(tools_cfg_str))
    critic_model = None
    if critic_weights_str and Path(critic_weights_str).is_file():
        critic_model = MultiTaskCellCriticV2Model.from_canonical_bytes(Path(critic_weights_str).read_bytes())
    _executor, registry, policy = HybridCascadeExecutor.from_tools_config(
        cfg, critic_model=critic_model, threshold=threshold
    )
    page_img = obs.rectified_rgb
    router = CascadeRouter()
    addr = {"code": doc_code, "page": pno}
    critic_scores = None
    critic_scored = 0
    if critic_model is not None and page_img is not None:
        critic_scores = router.collect_critic_scores(
            rows, page_image=page_img, policy=policy, registry=registry, address_base=addr
        )
        critic_scored = len(critic_scores)
    rep = router.route_page(
        rows,
        page_image=page_img,
        policy=policy,
        registry=registry,
        address_base=addr,
        critic_scores=critic_scores,
    )
    total_t = local_ok = 0
    disputed: list[str] = []
    for dec in rep.decisions:
        total_t += 1
        if dec.action in ("escalate_agent", "gap"):
            disputed.append(f"p{pno}:{dec.target_id}")
        else:
            local_ok += 1
    return pno, corr_int, page_dict, total_t, local_ok, disputed, critic_scored


def _run_pdf_pages_flat(
    pdf_docs: list[dict[str, Any]],
    unpacked: Path,
    *,
    tools_cfg_str: str,
    cw_str: str | None,
    threshold: float,
    workers: int,
) -> dict[str, tuple[dict[str, Any], list[dict[str, Any]]]]:
    p_tasks: list[tuple[str, dict[str, Any], str, str, str | None, float, int | None]] = []
    for doc in pdf_docs:
        src = unpacked / doc["file"]
        for req in build_pdf_requests(src):
            p_tasks.append((str(src), req, doc["code"], tools_cfg_str, cw_str, threshold, None))
    if workers > 1 and len(p_tasks) > 1:
        with ProcessPoolExecutor(max_workers=min(workers, len(p_tasks))) as pool:
            raw_results = list(pool.map(_observe_and_route_page, p_tasks))
    else:
        raw_results = [_observe_and_route_page(t) for t in p_tasks]

    grouped: dict[str, list[tuple[int, int | None, dict[str, Any], int, int, list[str], int]]] = {
        d["code"]: [] for d in pdf_docs
    }
    task_by_key: dict[tuple[str, int], tuple[str, dict[str, Any], str, str, str | None, float, int | None]] = {}
    for task, res in zip(p_tasks, raw_results, strict=False):
        grouped[task[2]].append(res)
        task_by_key[(task[2], res[0])] = task

    # Pass 2: propagate majority 90°/270° volume orientation consensus to outlier pages.
    retry_keys: list[tuple[str, int]] = []
    retry_tasks: list[tuple[str, dict[str, Any], str, str, str | None, float, int | None]] = []
    for code, rows in grouped.items():
        maj_cw = compute_volume_consensus([corr for _pno, corr, *_rest in rows])
        if maj_cw is not None:
            for pno, corr, *_rest in rows:
                if corr != maj_cw:
                    src_s, req, dc, tc, cw, thr, _old = task_by_key[(code, pno)]
                    retry_keys.append((code, pno))
                    retry_tasks.append((src_s, req, dc, tc, cw, thr, maj_cw))
    if retry_tasks:
        if workers > 1 and len(retry_tasks) > 1:
            with ProcessPoolExecutor(max_workers=min(workers, len(retry_tasks))) as pool:
                retry_res = list(pool.map(_observe_and_route_page, retry_tasks))
        else:
            retry_res = [_observe_and_route_page(t) for t in retry_tasks]
        for (code, pno), new_row in zip(retry_keys, retry_res, strict=False):
            grouped[code] = [new_row if r[0] == pno else r for r in grouped[code]]

    out: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    for code, rows in grouped.items():
        rows.sort(key=lambda r: r[0])
        total_targets = local_resolved = critic_scored_total = 0
        disputed_candidates: list[str] = []
        pages_out: list[dict[str, Any]] = []
        for _pno, _corr, page_dict, tt, lr, disp, cs in rows:
            pages_out.append(page_dict)
            total_targets += tt
            local_resolved += lr
            disputed_candidates.extend(disp)
            critic_scored_total += cs
        out[code] = (
            {
                "total_targets": total_targets,
                "local_resolved": local_resolved,
                "disputed_tail_count": len(disputed_candidates),
                "critic_scored_cells": critic_scored_total,
                "blind_first_candidates": disputed_candidates[:20],
            },
            pages_out,
        )
    return out


def _individual_only(*, gold_only: bool, allow_silver_preview: bool) -> bool:
    """Preview is a property of the selection mode, independent of archive readiness."""
    return gold_only and not allow_silver_preview


def run_comparative_eval(
    plan: list[dict[str, Any]],
    *,
    tools_config_path: Path,
    snapshots_dir: Path,
    gold_only: bool,
    allow_silver_preview: bool,
    codes: Sequence[str] | None,
    max_calls: int,
    critic_weights: Path | None = None,
    threshold: float = 0.85,
    workers: int = 1,
) -> list[dict[str, Any]]:
    """Run reproducible local-OCR vs agent-profile comparison on selected PDF documents."""
    approved, _ = inspect_gold_gate(snapshots_dir)
    if _individual_only(gold_only=gold_only, allow_silver_preview=allow_silver_preview):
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
        if d["format"].lower() == "pdf" and d["code"] in ref_by_id and (wanted is None or d["code"] in wanted)
    ]
    cw_str = str(critic_weights) if critic_weights is not None else None
    per_doc_pages = _run_pdf_pages_flat(
        pdf_docs,
        unpacked,
        tools_cfg_str=str(tools_config_path),
        cw_str=cw_str,
        threshold=threshold,
        workers=workers,
    )
    cmp = TwoLevelComparator()
    local_metrics: dict[str, dict[str, Any]] = {}
    for doc in pdf_docs:
        tail, pages = per_doc_pages[doc["code"]]
        actual = {
            "schema": "reference-snapshot/1",
            "snapshot_id": doc["code"],
            "source_sha": doc["sha"],
            "family_id": str(doc["family"]),
            "cohort": "validation",
            "status": "silver",
            "provenance": {
                "generator": "local-ocr/1",
                "model": "tesseract-best",
                "reviewer": None,
                "discrepancies": [],
            },
            "pages": pages,
        }
        rep = cmp.compare(ref_by_id[doc["code"]], actual)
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

    cfg = ToolsConfig.from_file(tools_config_path)
    if cfg.agent_bundle is None:
        raise ValueError("tools config missing agent_bundle")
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
                "total_targets": sum(m["disputed_tail"]["total_targets"] for m in local_metrics.values()),
                "critic_scored_cells": sum(m["disputed_tail"]["critic_scored_cells"] for m in local_metrics.values()),
            }
            results.append(entry)
            continue
        bundle = replace(
            cfg.agent_bundle,
            profiles={**cfg.agent_bundle.profiles, pid: replace(prof, max_calls_per_run=max(1, max_calls))},
        )
        facade = AgentFacade(bundle, pdf_rasterizer=worker.rasterize)
        calls_ok = calls_total = 0
        latencies_ms: list[int] = []
        for doc in pdf_docs:
            if calls_total >= max_calls:
                break
            tail_info = local_metrics[doc["code"]]["disputed_tail"]
            if tail_info["disputed_tail_count"] == 0:
                continue
            art = MediaArtifact.from_pdf_page(
                unpacked / doc["file"],
                page_no=1,
                address={"code": doc["code"], "page": 1, "tail": tail_info["blind_first_candidates"][:4]},
            )
            resp = facade.execute(
                "visual_page_extract",
                art,
                variables={"doc_code": doc["code"], "page_no": 1, "total_pages": 1},
                constraints=SelectionPolicy(preferred_profile=pid),
            )
            calls_total += 1
            calls_ok += int(resp.ok)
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools-config", type=Path, default=DEFAULT_TOOLS_CONFIG)
    parser.add_argument("--snapshots", type=Path, default=DEFAULT_SNAPSHOTS)
    parser.add_argument("--gold-only", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--allow-silver-preview", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--run-eval", action="store_true")
    parser.add_argument("--codes", nargs="*", default=None)
    parser.add_argument("--max-calls", type=int, default=4)
    parser.add_argument("--critic-weights", type=Path, default=None)
    parser.add_argument("--threshold", type=float, default=0.85)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    _approved, gold_gate = inspect_gold_gate(args.snapshots)
    plan = build_matrix_plan(args.tools_config)
    _critic_reg, critic_info = _load_critic(args.critic_weights)
    critic_info["threshold"] = float(args.threshold)
    individual_only = _individual_only(gold_only=args.gold_only, allow_silver_preview=args.allow_silver_preview)

    if args.run_eval:
        if individual_only and not gold_gate["eligible_for_formal_eval"]:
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
            critic_weights=args.critic_weights,
            threshold=float(args.threshold),
            workers=max(1, int(args.workers)),
        )

    payload = {
        "schema": "ocr-matrix/1",
        "tools_config": str(args.tools_config),
        "dry_run": bool(args.dry_run or not args.run_eval),
        "gold_only": individual_only,
        "non_promotable_silver_preview": not individual_only,
        "gold_gate": gold_gate,
        "local_engines": _probe_local_engines(),
        "critic_v2": critic_info,
        "combinations": plan,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.out.with_suffix(".md").write_text(render_matrix_markdown(payload), encoding="utf-8")
    print(
        f"Matrix: {len(plan)} combinations (gold={gold_gate['gold_approved']}/{gold_gate['total_snapshots']}) -> {args.out}"
    )
    for row in plan:
        st = "ready" if row.get("eligible") else (row.get("failure_status") or row.get("status"))
        print(f"  {row['id']:28s} {row['local_ocr']:10s} + {row['agent_profile']:12s} ({row.get('model', '-')}) [{st}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
