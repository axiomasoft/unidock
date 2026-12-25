"""Consolidated stage 18 PDF/OCR benchmark runner with optional live AGY escalation.

Runs all 13 PDFs from the 71-input local regression corpus through the local CPU OCR
pipeline (`adapters.ocr.engines.local.observe`), evaluates `ocr`, `prepared`, `combined`, `retry`,
optionally escalates a bounded disputed/missed tail via `EvidenceBundle` + `CascadeRouter`
to live `agy`, classifies errors (comma/sign/zero/unit/frame), validates the `progress/1`
report, and writes `stage18-summary.{json,md}` to `target/reports/`.
"""

import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import json
import math
from pathlib import Path
import shutil
import subprocess
import time

from PIL import Image

from adapters.host.projections.tables import Table, decimal
from adapters.ocr.engines import local, worker
from adapters.ocr.cascade.cascade import CascadePolicy, CascadeRouter, CascadeScheme
from adapters.ocr.cascade.evidence import EvidenceBundle, crop_evidence_png
from adapters.ocr.engines.registry import default_registry
from benchmarks.storage import batch
from benchmarks.corpus import ARCHIVE, ROOT, check, documents, prepare, scan, sha
from benchmarks.ocr.ocr_fields import COM, CONTROLS, MODES, SSR, SSR1, SSR2, correct, load_policy, score
from benchmarks.ocr.pdf_scan import SCAN
from ops.scratch import Scratch
from tools.learning.offload import OffloadMetrics, evaluate_offloading
from tools.progress import baseline, report

CANVAS_SIZES = {
    SCAN: (1710.0, 1209.0),
    COM: (595.08, 841.68),
    SSR1: (595.0, 841.0),
    SSR2: (615.36, 844.08),
    SSR: (1500.0, 1200.0),
}
MAX_PAGES = 32
AGY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["value"],
    "properties": {
        "value": {
            "type": ["string", "null"],
            "description": "Plain transcribed text or number only (no JSON wrapper), or null if unreadable.",
        }
    },
}


def _wrap_table_items(code, page_no, method_sha, source_sha, obs_rows):
    items = []
    for idx, obs in enumerate(obs_rows, 1):
        items.append(
            {
                "address": {
                    "v": 1,
                    "space": "summary",
                    "rev": code,
                    "snap": f"snap-{code}",
                    "part": f"ocr{page_no}",
                    "ref": f"ocr{page_no}-row{idx}",
                    "selector": {"kind": "record", "path": [str(idx)]},
                },
                "value": {
                    "v": 1,
                    "row": idx,
                    "page": page_no,
                    "source_sha": source_sha,
                    "method": method_sha,
                    "cells": {},
                    "strings": {},
                    "observation": obs,
                },
            }
        )
    return items


def _classify_error(role, predicted_text, expected_text, state):
    """Classify a single target failure into comma, sign, zero, unit or frame."""
    if state in ("missing", "unknown"):
        return "frame"
    if state == "value":
        return "frame"
    if predicted_text is None:
        return "frame"
    pred = " ".join(predicted_text.split())
    exp = str(expected_text).strip()
    is_num = role.startswith(("amount", "com_qty", "com_price", "com_total", "com_grand_total", "ssr8_total"))
    if is_num:
        dp = decimal(pred)
        try:
            de = Decimal(exp)
        except Exception:
            de = None
        if dp is not None and de is not None:
            if dp == -de and de != 0:
                return "sign"
            if (dp == 0) != (de == 0):
                return "zero"
            if dp != 0 and de != 0:
                ratio = abs(dp / de)
                if ratio in (Decimal(10), Decimal(100), Decimal(1000), Decimal("0.1"), Decimal("0.01"), Decimal("0.001")):
                    return "comma"
        pred_digits = "".join(c for c in pred if c.isdigit())
        exp_digits = "".join(c for c in exp if c.isdigit())
        if pred_digits and pred_digits == exp_digits:
            if ("-" in pred or "−" in pred) != exp.startswith("-"):
                return "sign"
            return "comma"
        if pred in ("", "0", "0,00", "0.00") or exp in ("0", "0.00"):
            return "zero"
    if role.startswith(("com_unit", "tax")):
        return "unit"
    return "frame"


def _crop_control_300dpi(pdf_path, code, page_no, box):
    _, thumb = worker.render(pdf_path, page_no, 72)
    limit_dpi = math.floor(72 * math.sqrt(10_000_000 / ((thumb.width + 1) * (thumb.height + 1))))
    render_dpi = max(72, min(300, limit_dpi))
    im = worker.poppler(pdf_path, page_no, render_dpi).convert("RGB")
    if code == SCAN and im.height > im.width:
        im = im.rotate(90, expand=True)
    cw, ch = CANVAS_SIZES[code]
    sx, sy = im.width / cw, im.height / ch
    l, t, r, b = box
    px_box = (
        max(0, int(l * sx)),
        max(0, int(t * sy)),
        min(im.width, int(r * sx)),
        min(im.height, int(b * sy)),
    )
    if render_dpi < 300:
        crop = im.crop((max(0, px_box[0] - 8), max(0, px_box[1] - 8),
                        min(im.width, px_box[2] + 8), min(im.height, px_box[3] + 8)))
        scale = 300.0 / render_dpi
        up = crop.resize((max(1, round(crop.width * scale)), max(1, round(crop.height * scale))), Image.Resampling.LANCZOS)
        png_bytes, size, _ = crop_evidence_png(up, (0, 0, up.width, up.height), dpi=300, pad=0)
        return png_bytes, size, px_box
    png_bytes, size, _ = crop_evidence_png(im, px_box, dpi=300, pad=12)
    return png_bytes, size, px_box


def _unwrap_agy_value(val):
    if isinstance(val, str):
        s = val.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                inner = json.loads(s)
                if isinstance(inner, dict) and "value" in inner:
                    return inner["value"]
            except ValueError:
                pass
    return val


def _call_agy(bundle, work_dir):
    crop_path = work_dir / "crop.png"
    ctx_path = work_dir / "context.json"
    schema_path = work_dir / "schema.json"
    crop_path.write_bytes(bundle.png_bytes)
    ctx_path.write_text(
        json.dumps(
            {
                "bundle_id": bundle.bundle_id,
                "address": bundle.address,
                "ocr_candidates": list(bundle.candidates),
                "note": "Transcribe ONLY the exact target text/number visible inside crop.png. Keep Russian decimal comma, sign, and spacing.",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    schema_path.write_text(json.dumps(AGY_SCHEMA), encoding="utf-8")
    prompt = (
        f"Read the image {crop_path} and context {ctx_path}. "
        "Transcribe the exact target value shown in the cropped image (preserve Russian decimal comma, sign, units if shown, and exact text). "
        "Do not guess missing characters. "
        "Set the schema field \"value\" to ONLY the plain transcribed string (for example \"3 326,43\"), NOT nested JSON."
    )
    cmd = [
        "agy",
        "-p",
        prompt,
        "--mode",
        "plan",
        "--sandbox",
        "--no-server",
        "--disable-slash-commands",
        "--print-timeout",
        "90s",
        "--output-format",
        "json",
        "--json-schema",
        str(schema_path),
        "--add-dir",
        str(work_dir),
    ]
    start = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=110, check=False)
    elapsed = round(time.monotonic() - start, 3)
    if proc.returncode != 0:
        return None, f"exit_{proc.returncode}", elapsed
    raw = proc.stdout.strip()
    if not raw:
        return None, "empty_stdout", elapsed
    event = json.loads(raw)
    if event.get("status") != "SUCCESS" or event.get("error") or event.get("timeout"):
        return None, str(event.get("status") or event.get("error") or "failed"), elapsed
    structured = event.get("structured_output")
    if isinstance(structured, dict) and "value" in structured:
        return _unwrap_agy_value(structured["value"]), "ok", elapsed
    resp = event.get("response")
    if isinstance(resp, str) and resp.strip():
        parsed = json.loads(resp)
        if isinstance(parsed, dict) and "value" in parsed:
            return _unwrap_agy_value(parsed["value"]), "ok", elapsed
    return None, "invalid_output", elapsed


def _render_markdown(summary_data):
    prog = summary_data["progress"]["runs"]["stage18_summary"]
    lines = [
        "# Сводный отчёт этапа 18 (`18.8`)",
        "",
        f"- **Метод OCR (`method.lock` SHA-256)**: `{summary_data['method_sha']}`",
        f"- **Baseline SHA-256 (`regression.json` inventory)**: `{summary_data['baseline_inventory_sha256']}`",
        f"- **Документов PDF в прогоне**: `{summary_data['pdf_count']}` (5 сметных, 8 отрицательных)",
        f"- **Целевых полей**: `{summary_data['total_targets']}`",
        "",
        "## Накопительная таблица режимов (`progress/1`)",
        "",
        "| Режим | Pair | Value | Wrong | Missing | Неверные адреса | Внешние вызовы |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for mode, data in prog["modes"].items():
        all_row = data["totals"]["all"]
        lines.append(
            f"| `{mode}` | {all_row['pair']} | {all_row['value']} | {all_row['wrong']} | "
            f"{all_row['missing']} | {all_row.get('address_wrong', 0)} | {all_row.get('external_calls', 0)} |"
        )
    lines.extend(["", "## Недоступные / не замеряемые в этой среде режимы", ""])
    for mode, reason in prog["unavailable"].items():
        lines.append(f"- `{mode}`: `{reason}`")

    lines.extend(["", "## Разбор ошибок по 5 классам (`comma`/`sign`/`zero`/`unit`/`frame`)", ""])
    lines.append("| Режим | comma | sign | zero | unit | frame |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for mode, errs in summary_data["error_classes"].items():
        lines.append(
            f"| `{mode}` | {errs.get('comma', 0)} | {errs.get('sign', 0)} | "
            f"{errs.get('zero', 0)} | {errs.get('unit', 0)} | {errs.get('frame', 0)} |"
        )

    lines.extend(["", "## Арифметические проверки", ""])
    for code, checks in summary_data["arithmetic"].items():
        lines.append(f"- `{code}`: `{json.dumps(checks, ensure_ascii=False, sort_keys=True)}`")

    lines.extend(["", "## Статусы страниц OCR (`18.2`)", ""])
    lines.append(f"- `{json.dumps(summary_data['page_statuses'], ensure_ascii=False, sort_keys=True)}`")

    if summary_data.get("agy_escalation"):
        esc = summary_data["agy_escalation"]
        lines.extend(["", "## Живая эскалация спорного хвоста в `agy` (`EvidenceBundle` 300 DPI)", ""])
        lines.append(f"- **Попыток эскалации**: `{esc['attempted']}` (успешных ответов: `{esc['succeeded']}`, исправлено в `pair`: `{esc['recovered_pairs']}`)")
        if esc.get("offloading"):
            lines.append(f"- **Gradual Offloading**: `{json.dumps(esc['offloading'], ensure_ascii=False, sort_keys=True)}`")
        lines.append("")
        lines.append("| Документ | Стр. | Роль | Статус | Кандидат OCR | Ответ `agy` | Верно | Сек. |")
        lines.append("|---|---:|---|---|---|---|---|---:|")
        for item in esc["calls"]:
            lines.append(
                f"| `{item['code']}` | {item['page']} | `{item['role']}` | `{item['status']}` | "
                f"`{item['ocr_candidate']}` | `{item['agy_value']}` | `{item['correct']}` | {item['seconds']} |"
            )

    lines.extend(["", "## Ограничения приёмки", ""])
    lines.append(
        "- Штатное включение PDF/OCR по умолчанию остаётся закрытым до независимой 60-семейной "
        "выборки D15 и приёмки E05 (этап 21)."
    )
    return "\n".join(lines) + "\n"


def run_summary(out_dir: Path, *, use_agy: bool = False, max_agy: int = 8, from_cache: Path | None = None, policy=None):
    active_policy = policy if policy is not None else load_policy(None)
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

    mode_rows = {m: [] for m in ("code", *MODES)}
    error_classes = {m: Counter() for m in ("code", *MODES)}
    arithmetic = {}
    page_statuses = Counter()
    per_doc_stats = {}
    escalation_candidates = []
    router = CascadeRouter()
    registry = default_registry(gpu_available=False)
    policy = CascadePolicy(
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
            for idx, role, page_no, box in CONTROLS.get(code, ()):
                st = row["targets"][idx]
                if st != "pair" and page_no <= n_pages:
                    is_num = role.startswith(("amount", "com_qty", "com_price", "com_total", "com_grand_total", "ssr8_total"))
                    priority = (0 if st == "wrong" else 1, 0 if is_num else 1, code, idx)
                    escalation_candidates.append(
                        (priority, code, pdf_path, doc["sha"], page_no, idx, role, box, None)
                    )
        pdf_iter = ()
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
                policy=policy,
                registry=registry,
                address_base={"code": code, "page": pno, "source_sha": doc["sha"]},
            )
            cascade_local_accepted += sum(1 for d in crep.decisions if d.action == "accept_local")
            cascade_escalated += sum(1 for d in crep.decisions if d.action == "escalate_agent")
            items = _wrap_table_items(code, pno, method_sha, doc["sha"], obs_rows)
            tables[pno] = Table(items)

        elapsed = round(time.monotonic() - t0, 3)
        per_doc_stats[code] = dict(
            pages=n_pages,
            words=doc_words,
            conflicts=doc_conflicts,
            seconds=elapsed,
        )

        # code mode baseline (no OCR extraction on PDF)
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

        predictions = {m: active_policy.extract(tables, profiles) for m, profiles in MODES.items()}
        for mode, selected in predictions.items():
            states, audit, _ = score(code, gold, selected)
            if code not in gold_paths or not gold:
                check(len(selected) == 0, f"unexpected false proposal on negative PDF {code} ({mode})")
            check(audit["address_wrong"] == 0, f"wrong address on {code} ({mode})")
            arith = active_policy.check_arithmetic(code, tables, MODES[mode], selected)
            if arith is not None:
                arithmetic.setdefault(code, {})[mode] = arith

            for idx, role, page_no, box in CONTROLS.get(code, ()):
                st = states[idx]
                if st != "pair":
                    pred_txt = selected[role][1].text if role in selected else None
                    error_classes[mode][_classify_error(role, pred_txt, gold[idx], st)] += 1
                    if mode == "retry" and code in gold_paths and page_no <= n_pages:
                        is_num = role.startswith(("amount", "com_qty", "com_price", "com_total", "com_grand_total", "ssr8_total"))
                        priority = (0 if st == "wrong" else 1, 0 if is_num else 1, code, idx)
                        escalation_candidates.append(
                            (priority, code, pdf_path, doc["sha"], page_no, idx, role, box, pred_txt)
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
    if use_agy and shutil.which("agy"):
        # Persist local CPU results immediately before external calls so no work is lost on error.
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "stage18-local-cache.json").write_text(
            json.dumps(
                dict(
                    method_sha=method_sha,
                    mode_rows=mode_rows,
                    error_classes={m: dict(c) for m, c in error_classes.items()},
                    arithmetic=arithmetic,
                    page_statuses=dict(page_statuses),
                    cascade_counts=dict(local_accepted=cascade_local_accepted, escalated_to_agent=cascade_escalated),
                    per_doc_stats=per_doc_stats,
                ),
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        escalation_candidates.sort(key=lambda t: t[0])
        selected_tail = escalation_candidates[:max_agy]
        agy_rows = [dict(r, targets=list(r["targets"])) for r in mode_rows["retry"]]
        agy_by_code = {r["code"]: r for r in agy_rows}
        calls_log = []
        recovered = 0
        succeeded = 0
        for _, code, pdf_path, src_sha, page_no, idx, role, box, ocr_pred in selected_tail:
            png_bytes, size, px_box = _crop_control_300dpi(pdf_path, code, page_no, box)
            bundle = EvidenceBundle.create(
                address={"code": code, "page": page_no, "role": role, "box_px_300": list(px_box), "source_sha": src_sha},
                png_bytes=png_bytes,
                image_size=size,
                dpi=300,
                candidates=((ocr_pred,) if ocr_pred else ()),
            )
            with Scratch() as work:
                val, status, secs = _call_agy(bundle, Path(work))
            is_correct = False
            if status == "ok":
                succeeded += 1
                row = agy_by_code[code]
                row["external_calls"] += 1
                row["seconds"] = round(row.get("seconds", 0.0) + secs, 3)
                if val is not None and correct(role, str(val), gold_by_code[code][idx]):
                    is_correct = True
                    prev_state = row["targets"][idx]
                    if prev_state != "pair":
                        row["targets"][idx] = "pair"
                        if prev_state == "missing":
                            row["address_correct"] += 1
                        elif prev_state == "value":
                            row["address_wrong"] = max(0, row["address_wrong"] - 1)
                            row["address_correct"] += 1
                        recovered += 1
                elif val is not None and row["targets"][idx] == "missing":
                    row["targets"][idx] = "wrong"
                    row["address_correct"] += 1
            calls_log.append(
                dict(
                    code=code,
                    page=page_no,
                    role=role,
                    bundle_id=bundle.bundle_id,
                    status=status,
                    ocr_candidate=ocr_pred,
                    agy_value=val,
                    correct=is_correct,
                    seconds=secs,
                )
            )
        for row in agy_rows:
            code = row["code"]
            for idx, role, _, _ in CONTROLS.get(code, ()):
                st = row["targets"][idx]
                if st != "pair":
                    pred_txt = None
                    for item in calls_log:
                        if item["code"] == code and item["role"] == role and item["status"] == "ok":
                            pred_txt = str(item["agy_value"]) if item["agy_value"] is not None else None
                    error_classes["agy"] = error_classes.get("agy", Counter())
                    error_classes["agy"][_classify_error(role, pred_txt, gold_by_code[code][idx], st)] += 1
        mode_rows["agy"] = agy_rows
        total_targets = sum(len(gold_by_code[d["code"]]) for d in pdf_docs)
        retry_pairs = sum(r["targets"].count("pair") for r in mode_rows["retry"])
        agy_pairs = sum(r["targets"].count("pair") for r in agy_rows)
        agy_wrong_addr = sum(r["address_wrong"] for r in agy_rows)
        offload = evaluate_offloading(
            OffloadMetrics(total_targets, retry_pairs, 0, total_targets - retry_pairs),
            OffloadMetrics(total_targets, agy_pairs, agy_wrong_addr, len(selected_tail)),
        )
        agy_info = dict(
            attempted=len(selected_tail),
            succeeded=succeeded,
            recovered_pairs=recovered,
            offloading=offload,
            calls=calls_log,
        )
    else:
        unavailable["agy"] = "disabled"

    # Verify baseline manifest integrity before building progress/1 report.
    baseline()
    prog_input = dict(
        run="stage18_summary",
        scope="probe",
        modes=mode_rows,
        unavailable=unavailable,
    )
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
    json_path = out_dir / "stage18-summary.json"
    md_path = out_dir / "stage18-summary.md"
    json_path.write_text(json.dumps(summary_data, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(_render_markdown(summary_data), encoding="utf-8")
    return json_path, md_path, summary_data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "target/reports")
    parser.add_argument("--agy", action="store_true", help="Escalate bounded disputed tail to live agy CLI")
    parser.add_argument("--max-agy", type=int, default=8)
    parser.add_argument("--from-cache", type=Path, default=None, help="Reuse stage18-local-cache.json")
    parser.add_argument("--policy", default=None, help="Optional external policy 'module:attr'")
    args = parser.parse_args()
    json_path, md_path, data = run_summary(
        args.out,
        use_agy=args.agy,
        max_agy=args.max_agy,
        from_cache=args.from_cache,
        policy=load_policy(args.policy),
    )
    modes = data["progress"]["runs"]["stage18_summary"]["modes"]
    print(f"wrote {json_path} and {md_path}")
    for mode, info in modes.items():
        all_row = info["totals"]["all"]
        print(f"  {mode:10s} pair={all_row['pair']}/{all_row['fields']} value={all_row['value']} wrong={all_row['wrong']} missing={all_row['missing']} addr_wrong={all_row.get('address_wrong', 0)} ext={all_row.get('external_calls', 0)}")
    if data.get("agy_escalation"):
        esc = data["agy_escalation"]
        print(f"  agy calls: attempted={esc['attempted']} succeeded={esc['succeeded']} recovered={esc['recovered_pairs']}")


if __name__ == "__main__":
    main()
