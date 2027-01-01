"""Consolidated PDF/OCR benchmark runner with optional external policy, controls, and AGY escalation.

Runs PDFs from the local regression corpus through the local CPU OCR pipeline
(`adapters.ocr.service.local.observe`), evaluates `ocr`, `prepared`, `combined`, `retry`,
optionally escalates a bounded disputed/missed tail via `EvidenceBundle` + `CascadeRouter`
to live `agy`, classifies errors (comma/sign/zero/unit/frame), validates the `progress/1`
report, and writes `ocr-summary.{json,md}` to `target/reports/`.
"""

import argparse
import json
import time
from collections import Counter
from pathlib import Path

from adapters.host.projections.tables import Table
from adapters.ocr.cascade.cascade import CascadePolicy, CascadeRouter, CascadeScheme
from adapters.ocr.engines import worker
from adapters.ocr.engines.registry import default_registry
from adapters.ocr.service import local
from benchmarks.corpus import ARCHIVE, ROOT, check, documents, prepare, scan, sha
from benchmarks.ocr.ocr_fields import MODES, load_controls, load_policy, normalize_control, score
from benchmarks.ocr.ocr_summary_agent import run_agent_escalation
from benchmarks.ocr.ocr_summary_agy import (
    AGY_SCHEMA,
    _call_agy,
    _crop_control_300dpi,
    _unwrap_agy_value,
)
from benchmarks.ocr.ocr_summary_report import (
    _classify_error,
    _is_numeric_expected,
    _render_markdown,
    _wrap_table_items,
    render_markdown,
)
from benchmarks.storage import batch
from tools.progress import baseline, report

MAX_PAGES = 32

__all__ = [
    "AGY_SCHEMA",
    "MAX_PAGES",
    "_call_agy",
    "_classify_error",
    "_crop_control_300dpi",
    "_render_markdown",
    "_unwrap_agy_value",
    "_wrap_table_items",
    "main",
    "render_markdown",
    "run_summary",
]


def run_summary(
    out_dir: Path,
    *,
    use_agy: bool = False,
    max_agy: int = 8,
    from_cache: Path | None = None,
    controls_path: Path | None = None,
    policy=None,
    agent_profile: str | None = None,
    tools_config_path: Path | None = None,
):
    active_policy = policy if policy is not None else load_policy(None)
    controls_map = load_controls(controls_path)
    inputs = prepare()
    index, files = scan(ARCHIVE, True)
    method_sha = sha((ROOT / "engines/ocr/method.lock").read_bytes())
    local.verify()

    pdf_docs = sorted(
        (doc for doc in documents(index) if doc["format"] == "pdf"),
        key=lambda d: d["code"],
    )
    fixtures = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
    gold_paths = {f["code"]: f["gold_path"] for f in fixtures}

    mode_rows: dict[str, list[dict]] = {m: [] for m in ("code", *MODES)}
    error_classes: dict[str, Counter[str]] = {m: Counter() for m in ("code", *MODES)}
    arithmetic = {}
    page_statuses: Counter[str] = Counter()
    per_doc_stats = {}
    escalation_candidates = []
    router = CascadeRouter()
    registry = default_registry(gpu_available=False)
    cascade_policy = CascadePolicy(
        scheme=CascadeScheme.CPU_HYBRID_AGENT,
        threshold=0.85,
        agent_grant=True,
        preferred_agent="agy",
        evidence_dpi=300,
    )
    cascade_local_accepted = 0
    cascade_escalated = 0

    gold_by_code = {}
    for doc in pdf_docs:
        code = doc["code"]
        gold = []
        if gold_paths.get(code):
            labels = json.loads(files["evaluator/" + gold_paths[code].removeprefix("resources/corpus/")])
            gold = [
                str(r[k])
                for e in labels["estimates"]
                for r in e["rows"]
                for k in batch.FIELDS
                if r.get(k) not in ("", None)
            ]
        gold_by_code[code] = gold

    if from_cache is not None:
        cached = json.loads(from_cache.read_text(encoding="utf-8"))
        check(cached["method_sha"] == method_sha, "cache method_sha mismatch")
        mode_rows = cached["mode_rows"]
        error_classes = {m: Counter(c) for m, c in cached["error_classes"].items()}
        arithmetic = cached["arithmetic"]
        page_statuses = Counter(cached["page_statuses"])
        per_doc_stats = cached["per_doc_stats"]
        cascade_local_accepted = cached["cascade_counts"]["local_accepted"]
        cascade_escalated = cached["cascade_counts"]["escalated_to_agent"]
        doc_by_code = {d["code"]: d for d in pdf_docs}
        for row in mode_rows["retry"]:
            code = row["code"]
            if code not in gold_paths:
                continue
            doc = doc_by_code[code]
            group_dir = "common" if doc["group"] == "common" else "estimates"
            pdf_path = inputs / group_dir / Path(doc["file"]).name
            n_pages = per_doc_stats[code]["pages"]
            doc_ctrl = controls_map.get(code) or {}
            entries = doc_ctrl.get("controls", ()) if isinstance(doc_ctrl, dict) else ()
            for entry in entries:
                idx, role, page_no, box, kind = normalize_control(entry)
                check(type(idx) is int and 0 <= idx < len(gold_by_code[code]), "control index out of bounds")
                st = row["targets"][idx]
                if st != "pair" and page_no <= n_pages:
                    is_num = kind == "number" or _is_numeric_expected(gold_by_code[code][idx])
                    priority = (0 if st == "wrong" else 1, 0 if is_num else 1, code, idx)
                    escalation_candidates.append(
                        (priority, code, pdf_path, doc["sha"], page_no, idx, role, box, kind, None)
                    )
        pdf_iter = []
    else:
        pdf_iter = pdf_docs

    for doc in pdf_iter:
        code = doc["code"]
        group_dir = "common" if doc["group"] == "common" else "estimates"
        pdf_path = inputs / group_dir / Path(doc["file"]).name
        check(pdf_path.is_file(), f"missing pdf {pdf_path}")
        gold = gold_by_code[code]

        t0 = time.monotonic()
        info = worker.inventory(pdf_path)
        n_pages = min(info["pages"], MAX_PAGES)
        tables = {}
        doc_words = 0
        doc_conflicts = 0
        for pno in range(1, n_pages + 1):
            req = {
                "v": 1,
                "method": method_sha,
                "sha": doc["sha"],
                "bytes": doc["bytes"],
                "page": pno,
                "object": [pno, 0],
                "rotate": 0,
                "images": [],
            }
            obs_rows = local.observe(pdf_path, req)
            region = obs_rows[0]
            page_statuses[region.get("status", "OK")] += 1
            doc_words += sum(1 for r in obs_rows if r.get("kind") == "word")
            doc_conflicts += int((region.get("uncertainty_summary") or {}).get("conflict_count", 0))
            crep = router.route_page(
                obs_rows,
                page_image=None,
                policy=cascade_policy,
                registry=registry,
                address_base={"code": code, "page": pno, "source_sha": doc["sha"]},
            )
            cascade_local_accepted += sum(1 for d in crep.decisions if d.action == "accept_local")
            cascade_escalated += sum(1 for d in crep.decisions if d.action == "escalate_agent")
            items = _wrap_table_items(code, pno, method_sha, doc["sha"], obs_rows)
            tables[pno] = Table(items)

        elapsed = round(time.monotonic() - t0, 3)
        per_doc_stats[code] = dict(pages=n_pages, words=doc_words, conflicts=doc_conflicts, seconds=elapsed)

        mode_rows["code"].append(
            dict(
                code=code,
                accepted=True,
                complete=False,
                targets=["missing"] * len(gold),
                pages=n_pages,
                words=0,
                external_calls=0,
                address_correct=0,
                address_wrong=0,
                conflicts=0,
            )
        )
        for _ in gold:
            error_classes["code"]["frame"] += 1

        doc_ctrl = controls_map.get(code) or {}
        entries = doc_ctrl.get("controls", ()) if isinstance(doc_ctrl, dict) else ()
        geometry = doc_ctrl if isinstance(doc_ctrl, dict) else None
        predictions = {m: active_policy.extract(tables, profiles) for m, profiles in MODES.items()}
        for mode, selected in predictions.items():
            states, audit, _ = score(gold, selected, entries, geometry=geometry)
            if code not in gold_paths or not gold:
                check(len(selected) == 0, f"unexpected false proposal on negative PDF {code} ({mode})")
            check(audit["address_wrong"] == 0, f"wrong address on {code} ({mode})")
            arith = active_policy.check_arithmetic(code, tables, MODES[mode], selected)
            if arith is not None:
                arithmetic.setdefault(code, {})[mode] = arith

            for entry in entries:
                idx, role, page_no, box, kind = normalize_control(entry)
                st = states[idx]
                if st != "pair":
                    pred_txt = selected[role][1].text if role in selected else None
                    error_classes[mode][_classify_error(pred_txt, gold[idx], st, kind=kind)] += 1
                    if mode == "retry" and code in gold_paths and page_no <= n_pages:
                        is_num = kind == "number" or _is_numeric_expected(gold[idx])
                        priority = (0 if st == "wrong" else 1, 0 if is_num else 1, code, idx)
                        escalation_candidates.append(
                            (priority, code, pdf_path, doc["sha"], page_no, idx, role, box, kind, pred_txt)
                        )
            mode_rows[mode].append(
                dict(
                    code=code,
                    accepted=True,
                    complete=False,
                    targets=states,
                    pages=n_pages,
                    words=doc_words,
                    external_calls=0,
                    seconds=elapsed,
                    **audit,
                )
            )

    agy_info = None
    unavailable = {
        "gpu": "gpu_unavailable",
        "vlm": "gpu_unavailable",
        "paddle": "paddle_unavailable",
        "llm": "not_configured",
        "codex": "not_measured",
        "tuned": "synthetic_only",
    }
    active_profile = agent_profile or ("agy-helium" if use_agy else None)
    if active_profile:
        agy_info = run_agent_escalation(
            out_dir,
            method_sha=method_sha,
            mode_rows=mode_rows,
            error_classes=error_classes,
            arithmetic=arithmetic,
            page_statuses=page_statuses,
            cascade_local_accepted=cascade_local_accepted,
            cascade_escalated=cascade_escalated,
            per_doc_stats=per_doc_stats,
            escalation_candidates=escalation_candidates,
            controls_map=controls_map,
            gold_by_code=gold_by_code,
            pdf_docs=pdf_docs,
            max_calls=max_agy,
            profile_id=active_profile,
            tools_config_path=tools_config_path,
        )
        if agy_info.get("mode_key") == "codex":
            unavailable.pop("codex", None)
            unavailable["agy"] = "not_selected"
    else:
        unavailable["agy"] = "disabled"

    baseline()
    prog_input = dict(run="ocr_summary", scope="probe", modes=mode_rows, unavailable=unavailable)
    prog_report = report([prog_input])
    total_targets = sum(len(gold_by_code[d["code"]]) for d in pdf_docs)
    summary_data = dict(
        method_sha=method_sha,
        baseline_inventory_sha256=prog_report["inventory_sha256"],
        pdf_count=len(pdf_docs),
        total_targets=total_targets,
        page_statuses=dict(page_statuses),
        cascade_counts=dict(local_accepted=cascade_local_accepted, escalated_to_agent=cascade_escalated),
        per_doc_stats=per_doc_stats,
        arithmetic=arithmetic,
        error_classes={m: dict(c) for m, c in error_classes.items()},
        agy_escalation=agy_info,
        progress=prog_report,
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "ocr-summary.json"
    md_path = out_dir / "ocr-summary.md"
    json_path.write_text(
        json.dumps(summary_data, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )
    md_path.write_text(_render_markdown(summary_data), encoding="utf-8")
    return json_path, md_path, summary_data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "target/reports")
    parser.add_argument("--agy", action="store_true", help="Shorthand for --agent-profile agy-helium")
    parser.add_argument(
        "--agent-profile", default=None, help="Configured tools-config/2 agent profile ID (e.g. agy-helium, codex-tera)"
    )
    parser.add_argument("--tools-config", type=Path, default=None, help="Path to tools-config/2 JSON file")
    parser.add_argument("--max-agy", type=int, default=8)
    parser.add_argument("--from-cache", type=Path, default=None, help="Reuse ocr-local-cache.json")
    parser.add_argument("--controls", type=Path, default=None, help="Optional external controls JSON manifest")
    parser.add_argument("--policy", default=None, help="Optional external policy 'module:attr'")
    args = parser.parse_args()
    json_path, md_path, data = run_summary(
        args.out,
        use_agy=args.agy,
        max_agy=args.max_agy,
        from_cache=args.from_cache,
        controls_path=args.controls,
        policy=load_policy(args.policy),
        agent_profile=args.agent_profile,
        tools_config_path=args.tools_config,
    )
    modes = data["progress"]["runs"]["ocr_summary"]["modes"]
    print(f"wrote {json_path} and {md_path}")
    for mode, info in modes.items():
        all_row = info["totals"]["all"]
        print(
            f"  {mode:10s} pair={all_row['pair']}/{all_row['fields']} value={all_row['value']} wrong={all_row['wrong']} missing={all_row['missing']} addr_wrong={all_row.get('address_wrong', 0)} ext={all_row.get('external_calls', 0)}"
        )
    if data.get("agy_escalation"):
        esc = data["agy_escalation"]
        print(
            f"  agy calls: attempted={esc['attempted']} succeeded={esc['succeeded']} recovered={esc['recovered_pairs']}"
        )


if __name__ == "__main__":
    main()
