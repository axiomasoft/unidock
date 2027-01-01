"""Turnkey evaluation acceptance CLI (never fabricates data or human ratings).

NW F1 is strictly a non-blocking diagnostic metric; Level-1 veto vector, 10/10 mutations,
50-pair comparator meta-eval, 4-channel IAA, and family_id isolation drive admission.

Subcommands:
  validate-manifest <manifest.json> [--known-json <known.json>]
  check-annotations <ratings.json> [--level nominal|ordinal|interval] [--n-boot 2000]
  check-mutations   [--out <report.json>]
  meta-eval         [--out <report.json>]
  promote-archive   <silver_dir> <gold_dir> [--boxes <boxes.json>] [--min-set-iou 0.5]
  evaluate-gates    <records.json> <ratings.json> [--out <report.json>] [--run-mutations] [--run-meta-eval]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from tools.eval.comparator_meta import run_comparator_meta_eval
from tools.eval.iaa import evaluate_four_channel_iaa
from tools.eval.mutations import run_mutation_suite
from tools.eval.silver_to_gold import SilverToGoldPipeline
from tools.eval.snapshots import load_archive, save_snapshot, validate_family_splits
from tools.eval.stats import (
    clopper_pearson_ci,
    cluster_bootstrap_by_family,
    krippendorff_alpha_ci,
    needleman_wunsch_aligned_f1,
)

ROOT = Path(__file__).resolve().parents[2]
_PROTOCOL_PATH = ROOT / "schemas/eval/v1/protocol.json"
_STOP_STATUSES = frozenset({"pending", "unknown", "timeout", "invalid", "unverified_identity"})


def _load_protocol() -> dict[str, Any]:
    return json.loads(_PROTOCOL_PATH.read_text(encoding="utf-8"))


def _read_json(path: Path) -> Any:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"invalid_input_file:{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _default_known_shas() -> set[str]:
    known: set[str] = set()
    baseline_dir = ROOT / "benchmarks/baseline"
    if baseline_dir.is_dir():
        for p in sorted(baseline_dir.glob("*.json")):
            if p.is_symlink():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                for key in ("sources", "entries", "items"):
                    items = data.get(key)
                    if isinstance(items, list):
                        for item in items:
                            if isinstance(item, dict) and isinstance(item.get("sha"), str):
                                known.add(item["sha"])
                    elif isinstance(items, dict):
                        for item in items.values():
                            if isinstance(item, dict) and isinstance(item.get("sha"), str):
                                known.add(item["sha"])
    return known


def cmd_validate_manifest(manifest_path: Path, known_path: Path | None = None) -> dict[str, Any]:
    protocol = _load_protocol()
    expected_strata: dict[str, int] = protocol["strata"]
    manifest = _read_json(manifest_path)
    if not isinstance(manifest, dict) or not isinstance(manifest.get("sources"), list):
        raise ValueError("manifest_must_contain_sources_list")
    sources: list[dict[str, Any]] = manifest["sources"]
    known = set(_read_json(known_path)) if known_path is not None else _default_known_shas()

    errors: list[str] = []
    counts = Counter(str(s.get("stratum", "")) for s in sources)
    if dict(counts) != expected_strata:
        errors.append(f"strata_mismatch:{dict(counts)}!={expected_strata}")

    seen_fields: dict[str, set[str]] = {"sha": set(), "family_id": set(), "template": set()}
    for idx, src in enumerate(sources):
        if not isinstance(src, dict):
            errors.append(f"invalid_source_entry:{idx}")
            continue
        if src.get("cohort") != "holdout":
            errors.append(f"non_holdout_cohort:{idx}:{src.get('cohort')}")
        for field in seen_fields:
            val = str(src.get(field) or "").strip()
            if not val:
                errors.append(f"missing_{field}:{idx}")
                continue
            if val in seen_fields[field]:
                errors.append(f"duplicate_{field}:{val}")
            if val in known:
                errors.append(f"overlap_with_known_{field}:{val}")
            seen_fields[field].add(val)

    return {
        "schema": "d15-manifest-check/1",
        "ok": not errors,
        "total_sources": len(sources),
        "expected_total": sum(expected_strata.values()),
        "strata": dict(counts),
        "known_count": len(known),
        "errors": errors,
    }


def cmd_check_annotations(ratings_path: Path, *, level: str = "nominal", n_boot: int = 2000) -> dict[str, Any]:
    protocol = _load_protocol()
    seed = int(protocol["seed"])
    payload = _read_json(ratings_path)
    if isinstance(payload, dict) and "channels" in payload:
        iaa_cfg = protocol.get("iaa_channels", {})
        thresholds = {
            "alpha_role": float(iaa_cfg.get("alpha_role_min_ci_low", 0.8)),
            "alpha_decimal": float(iaa_cfg.get("alpha_decimal_min_ci_low", 0.9)),
            "alpha_decimal_raw": float(iaa_cfg.get("alpha_decimal_min_raw", 0.97)),
            "gamma_2d_iou": float(iaa_cfg.get("gamma_2d_iou_min_ci_low", 0.85)),
            "alpha_struct": float(iaa_cfg.get("alpha_struct_min_ci_low", 0.9)),
        }
        res = evaluate_four_channel_iaa(payload["channels"], n_boot=n_boot, seed=seed, thresholds=thresholds)
        return {"schema": "d15-annotation-check/2", "ok": bool(res["passes_all"]), **res}
    matrix = payload["matrix"] if isinstance(payload, dict) else payload
    res = krippendorff_alpha_ci(matrix, level=level, n_boot=n_boot, seed=seed)
    return {"schema": "d15-annotation-check/1", "ok": bool(res["passes_gate"]), **res}


def cmd_check_mutations(*, out_path: Path | None = None) -> dict[str, Any]:
    res = run_mutation_suite()
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return res


def cmd_meta_eval(*, out_path: Path | None = None) -> dict[str, Any]:
    res = run_comparator_meta_eval()
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return res


def cmd_promote_archive(
    silver_dir: Path,
    gold_dir: Path,
    *,
    boxes_path: Path | None = None,
    min_set_iou: float = 0.5,
) -> dict[str, Any]:
    snapshots = load_archive(silver_dir)
    validate_family_splits(snapshots)
    boxes_by_snap: dict[str, dict[int, list[tuple[float, float, float, float]]]] = {}
    if boxes_path is not None:
        raw_boxes = _read_json(boxes_path)
        for snap_id, pages_map in raw_boxes.items():
            boxes_by_snap[str(snap_id)] = {
                int(pno): [(float(b[0]), float(b[1]), float(b[2]), float(b[3])) for b in boxes]
                for pno, boxes in pages_map.items()
            }

    pipeline = SilverToGoldPipeline(min_set_iou=min_set_iou)
    statuses: Counter[str] = Counter()
    disputed_ids: list[str] = []
    for snap in snapshots:
        ref_boxes = boxes_by_snap.get(str(snap["snapshot_id"]))
        promoted = pipeline.promote(snap, reference_boxes_by_page=ref_boxes)
        save_snapshot(gold_dir, promoted, update_manifest=True)
        statuses[promoted["status"]] += 1
        if promoted["status"] == "disputed":
            disputed_ids.append(str(promoted["snapshot_id"]))

    return {
        "schema": "d15-promote-archive/1",
        "ok": len(disputed_ids) == 0,
        "total": len(snapshots),
        "gold_verified": statuses["gold_verified"],
        "silver": statuses["silver"],
        "disputed": len(disputed_ids),
        "disputed_ids": disputed_ids,
    }


def _evaluate_iaa_stops(
    ratings_payload: Any,
    *,
    level: str,
    seed: int,
) -> tuple[dict[str, Any], dict[str, Any] | None, list[str]]:
    stops: list[str] = []
    if isinstance(ratings_payload, dict) and "channels" in ratings_payload:
        four_channel_res = evaluate_four_channel_iaa(ratings_payload["channels"], n_boot=2000, seed=seed)
        alpha_res = four_channel_res["channels"]["alpha_role"]
        if not four_channel_res["passes_all"]:
            for ch in four_channel_res["failed_channels"]:
                stops.append(f"iaa_channel_failed:{ch}")
        return alpha_res, four_channel_res, stops
    matrix = ratings_payload["matrix"] if isinstance(ratings_payload, dict) else ratings_payload
    alpha_res = krippendorff_alpha_ci(matrix, level=level, n_boot=2000, seed=seed)
    if not alpha_res["passes_gate"]:
        stops.append("krippendorff_alpha_below_0_800")
    return alpha_res, None, stops


def _evaluate_record_stops(
    records: list[dict[str, Any]],
    expected_strata: dict[str, int],
    protocol: dict[str, Any],
    seed: int,
) -> tuple[Counter[str], int, int, int, dict[str, Any], list[str]]:
    stops: list[str] = []
    strata_counts = Counter(str(r.get("stratum", "")) for r in records)
    if dict(strata_counts) != expected_strata:
        stops.append("strata_quota_mismatch")
    bad_status = sum(1 for r in records if str(r.get("status", "pending")) in _STOP_STATUSES)
    if bad_status:
        stops.append(f"open_or_invalid_slots:{bad_status}")
    unverified = sum(1 for r in records if not r.get("identity_verified", False))
    if unverified:
        stops.append(f"unverified_identity:{unverified}")
    crit_false = sum(int(r.get("critical_false_confirmations", 0)) for r in records)
    if crit_false > 0:
        stops.append(f"critical_false_confirmations:{crit_false}")
    boot_res = cluster_bootstrap_by_family(
        records,
        lambda rs: sum(float(r.get("diff", 0.0)) for r in rs) / len(rs),
        n_boot=int(protocol["bootstrap"]),
        seed=seed,
        alpha_sig=float(protocol["alpha"]),
    )
    if boot_res["n_families"] != sum(expected_strata.values()):
        stops.append(f"family_count_mismatch:{boot_res['n_families']}")
    if not boot_res["passes_zero_exclusion"] or boot_res["ci_low"] <= 0.0:
        stops.append("bootstrap_ci_includes_zero_or_negative")
    return strata_counts, bad_status, unverified, crit_false, boot_res, stops


def _compute_diagnostic_nw_f1(records: list[dict[str, Any]]) -> float | None:
    nw_scores: list[float] = []
    for r in records:
        if "gold_seq" in r and "pred_seq" in r:
            nw = needleman_wunsch_aligned_f1(r["gold_seq"], r["pred_seq"])
            if nw["f1"] is not None:
                nw_scores.append(float(nw["f1"]))
    return round(sum(nw_scores) / len(nw_scores), 6) if nw_scores else None


def cmd_evaluate_gates(
    records_path: Path,
    ratings_path: Path,
    *,
    level: str = "nominal",
    out_path: Path | None = None,
    run_mutations: bool = False,
    run_meta_eval: bool = False,
) -> dict[str, Any]:
    protocol = _load_protocol()
    seed = int(protocol["seed"])
    expected_strata: dict[str, int] = protocol["strata"]
    records: list[dict[str, Any]] = _read_json(records_path)
    ratings_payload = _read_json(ratings_path)

    alpha_res, four_channel_res, stops = _evaluate_iaa_stops(ratings_payload, level=level, seed=seed)
    strata_counts, bad_status, unverified, crit_false, boot_res, rec_stops = _evaluate_record_stops(
        records, expected_strata, protocol, seed
    )
    stops.extend(rec_stops)
    cp_crit = clopper_pearson_ci(min(crit_false, len(records)), len(records), alpha=float(protocol["alpha"]))
    mean_nw_f1 = _compute_diagnostic_nw_f1(records)

    mut_res: dict[str, Any] | None = run_mutation_suite() if run_mutations else None
    if mut_res is not None and not mut_res["passed"]:
        stops.append(f"mutation_gate_failed:{mut_res['score_label']}")
    meta_res: dict[str, Any] | None = run_comparator_meta_eval() if run_meta_eval else None
    if meta_res is not None and not meta_res["passed"]:
        stops.append("comparator_meta_eval_failed")

    verdict: dict[str, Any] = {
        "schema": "d15-acceptance-verdict/1",
        "protocol_version": protocol["version"],
        "admitted": len(stops) == 0,
        "stops": stops,
        "krippendorff_alpha": alpha_res,
        "cluster_bootstrap": boot_res,
        "clopper_pearson_critical": cp_crit,
        "mean_needleman_wunsch_f1": mean_nw_f1,
        "diagnostics": {"nw_f1_blocking": False, "mean_needleman_wunsch_f1": mean_nw_f1},
        "strata": dict(strata_counts),
        "bad_status_count": bad_status,
        "unverified_identity_count": unverified,
        "critical_false_confirmations": crit_false,
    }
    if four_channel_res is not None:
        verdict["four_channel_iaa"] = four_channel_res
    if mut_res is not None:
        verdict["mutation_gate"] = mut_res
    if meta_res is not None:
        verdict["comparator_meta_eval"] = meta_res
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(verdict, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return verdict


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Turnkey D15 acceptance pipeline CLI.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate-manifest")
    p_val.add_argument("manifest", type=Path)
    p_val.add_argument("--known-json", type=Path, default=None)

    p_ann = sub.add_parser("check-annotations")
    p_ann.add_argument("ratings", type=Path)
    p_ann.add_argument("--level", choices=("nominal", "ordinal", "interval"), default="nominal")
    p_ann.add_argument("--n-boot", type=int, default=2000)

    p_mut = sub.add_parser("check-mutations")
    p_mut.add_argument("--out", type=Path, default=None)

    p_meta = sub.add_parser("meta-eval")
    p_meta.add_argument("--out", type=Path, default=None)

    p_prom = sub.add_parser("promote-archive")
    p_prom.add_argument("silver_dir", type=Path)
    p_prom.add_argument("gold_dir", type=Path)
    p_prom.add_argument("--boxes", type=Path, default=None)
    p_prom.add_argument("--min-set-iou", type=float, default=0.5)

    p_eval = sub.add_parser("evaluate-gates")
    p_eval.add_argument("records", type=Path)
    p_eval.add_argument("ratings", type=Path)
    p_eval.add_argument("--level", choices=("nominal", "ordinal", "interval"), default="nominal")
    p_eval.add_argument("--out", type=Path, default=None)
    p_eval.add_argument("--run-mutations", action="store_true")
    p_eval.add_argument("--run-meta-eval", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "validate-manifest":
        res = cmd_validate_manifest(args.manifest, args.known_json)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["ok"] else 2
    if args.cmd == "check-annotations":
        res = cmd_check_annotations(args.ratings, level=args.level, n_boot=args.n_boot)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["ok"] else 2
    if args.cmd == "check-mutations":
        res = cmd_check_mutations(out_path=args.out)
        print(json.dumps({"score_label": res["score_label"], "passed": res["passed"]}, ensure_ascii=False))
        return 0 if res["passed"] else 2
    if args.cmd == "meta-eval":
        res = cmd_meta_eval(out_path=args.out)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["passed"] else 2
    if args.cmd == "promote-archive":
        res = cmd_promote_archive(args.silver_dir, args.gold_dir, boxes_path=args.boxes, min_set_iou=args.min_set_iou)
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["ok"] else 2
    res = cmd_evaluate_gates(
        args.records,
        args.ratings,
        level=args.level,
        out_path=args.out,
        run_mutations=args.run_mutations,
        run_meta_eval=args.run_meta_eval,
    )
    print(json.dumps({"admitted": res["admitted"], "stops": res["stops"]}, ensure_ascii=False))
    return 0 if res["admitted"] else 2


if __name__ == "__main__":
    sys.exit(main())
