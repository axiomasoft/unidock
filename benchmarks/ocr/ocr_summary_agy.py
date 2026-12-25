"""Optional live AGY escalation helpers for OCR summary benchmarks."""

from collections import Counter
import json
import math
from pathlib import Path
import subprocess
import time

from PIL import Image

from adapters.ocr.cascade.evidence import EvidenceBundle, crop_evidence_png
from adapters.ocr.engines import worker
from benchmarks.ocr.ocr_fields import correct, normalize_control
from benchmarks.ocr.ocr_summary_report import _classify_error
from ops.scratch import Scratch
from tools.learning.offload import OffloadMetrics, evaluate_offloading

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


def _crop_control_300dpi(pdf_path, page_no, box, *, geometry=None):
    _, thumb = worker.render(pdf_path, page_no, 72)
    limit_dpi = math.floor(72 * math.sqrt(10_000_000 / ((thumb.width + 1) * (thumb.height + 1))))
    render_dpi = max(72, min(300, limit_dpi))
    im = worker.poppler(pdf_path, page_no, render_dpi).convert("RGB")
    geo = geometry or {}
    if geo.get("rotate_90_ccw") and im.height > im.width:
        im = im.rotate(90, expand=True)
    canvas = geo.get("canvas")
    cw, ch = (float(canvas[0]), float(canvas[1])) if canvas else (float(thumb.width), float(thumb.height))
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
                "note": "Transcribe ONLY the exact target text/number visible inside crop.png. Keep decimal separator, sign, and spacing.",
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    schema_path.write_text(json.dumps(AGY_SCHEMA), encoding="utf-8")
    prompt = (
        f"Read the image {crop_path} and context {ctx_path}. "
        "Transcribe the exact target value shown in the cropped image (preserve decimal separator, sign, units if shown, and exact text). "
        "Do not guess missing characters. "
        "Set the schema field \"value\" to ONLY the plain transcribed string, NOT nested JSON."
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


def run_agy_escalation(
    out_dir: Path,
    *,
    method_sha: str,
    mode_rows: dict,
    error_classes: dict,
    arithmetic: dict,
    page_statuses: Counter,
    cascade_local_accepted: int,
    cascade_escalated: int,
    per_doc_stats: dict,
    escalation_candidates: list,
    controls_map: dict,
    gold_by_code: dict,
    pdf_docs: list,
    max_agy: int,
):
    """Persist local CPU cache and escalate bounded disputed tail to live agy CLI."""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "ocr-local-cache.json").write_text(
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
    for _, code, pdf_path, src_sha, page_no, idx, role, box, kind, ocr_pred in selected_tail:
        doc_ctrl = controls_map.get(code)
        geometry = doc_ctrl if isinstance(doc_ctrl, dict) else None
        png_bytes, size, px_box = _crop_control_300dpi(pdf_path, page_no, box, geometry=geometry)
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
            if val is not None and correct(str(val), gold_by_code[code][idx], kind=kind):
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
        doc_ctrl = controls_map.get(code) or {}
        entries = doc_ctrl.get("controls", ()) if isinstance(doc_ctrl, dict) else ()
        for entry in entries:
            idx, role, _, _, kind = normalize_control(entry)
            st = row["targets"][idx]
            if st != "pair":
                pred_txt = None
                for item in calls_log:
                    if item["code"] == code and item["role"] == role and item["status"] == "ok":
                        pred_txt = str(item["agy_value"]) if item["agy_value"] is not None else None
                error_classes["agy"] = error_classes.get("agy", Counter())
                error_classes["agy"][_classify_error(pred_txt, gold_by_code[code][idx], st, kind=kind)] += 1
    mode_rows["agy"] = agy_rows
    total_targets = sum(len(gold_by_code[d["code"]]) for d in pdf_docs)
    retry_pairs = sum(r["targets"].count("pair") for r in mode_rows["retry"])
    agy_pairs = sum(r["targets"].count("pair") for r in agy_rows)
    agy_wrong_addr = sum(r["address_wrong"] for r in agy_rows)
    offload = evaluate_offloading(
        OffloadMetrics(total_targets, retry_pairs, 0, total_targets - retry_pairs),
        OffloadMetrics(total_targets, agy_pairs, agy_wrong_addr, len(selected_tail)),
    )
    return dict(
        attempted=len(selected_tail),
        succeeded=succeeded,
        recovered_pairs=recovered,
        offloading=offload,
        calls=calls_log,
    )
