"""AgentFacade-backed OCR escalation helper (zero provider-specific logic in callers)."""

from __future__ import annotations

import json
import math
import time
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, TypedDict

from PIL import Image

from adapters.ocr.cascade.evidence import crop_evidence_png
from adapters.ocr.engines import worker
from adapters.ocr.engines.tools_config import ToolsConfig
from adapters.providers import AgentFacade, MediaArtifact, SelectionPolicy, USD8Wallet
from benchmarks.corpus.core import ROOT
from benchmarks.ocr.ocr_fields import correct, normalize_control
from benchmarks.ocr.ocr_summary_report import _classify_error
from tools.learning.offload import OffloadMetrics, evaluate_offloading

DEFAULT_TOOLS_CONFIG = ROOT / "deploy/tools.example.json"


class _AgentRow(TypedDict):
    code: str
    targets: list[str]
    external_calls: int
    address_correct: int
    address_wrong: int
    seconds: float


def crop_control_300dpi(
    pdf_path: Path, page_no: int, box: tuple[float, float, float, float], *, geometry: dict[str, Any] | None = None
):
    _, thumb = worker.render(pdf_path, page_no, 72)
    limit_dpi = math.floor(72 * math.sqrt(10_000_000 / ((thumb.width + 1) * (thumb.height + 1))))
    render_dpi = max(72, min(300, limit_dpi))
    im = worker.rasterize(pdf_path, page_no, render_dpi).convert("RGB")
    geo = geometry or {}
    if geo.get("rotate_90_ccw") and im.height > im.width:
        im = im.rotate(90, expand=True)
    canvas = geo.get("canvas")
    cw, ch = (float(canvas[0]), float(canvas[1])) if canvas else (float(thumb.width), float(thumb.height))
    sx, sy = im.width / cw, im.height / ch
    left, t, r, b = box
    px_box = (
        max(0, int(left * sx)),
        max(0, int(t * sy)),
        min(im.width, int(r * sx)),
        min(im.height, int(b * sy)),
    )
    if render_dpi < 300:
        crop = im.crop(
            (
                max(0, px_box[0] - 8),
                max(0, px_box[1] - 8),
                min(im.width, px_box[2] + 8),
                min(im.height, px_box[3] + 8),
            )
        )
        scale = 300.0 / render_dpi
        up = crop.resize(
            (max(1, round(crop.width * scale)), max(1, round(crop.height * scale))), Image.Resampling.LANCZOS
        )
        png_bytes, size, _ = crop_evidence_png(up, (0, 0, up.width, up.height), dpi=300, pad=0)
        return png_bytes, size, px_box
    png_bytes, size, _ = crop_evidence_png(im, px_box, dpi=300, pad=12)
    return png_bytes, size, px_box


def build_agent_facade_for_benchmark(
    *,
    tools_config_path: Path | None = None,
    profile_id: str | None = None,
    max_calls: int = 16,
) -> AgentFacade:
    if type(max_calls) is not int or max_calls < 0:
        raise ValueError("invalid_max_calls")
    cfg = ToolsConfig.from_file(tools_config_path or DEFAULT_TOOLS_CONFIG)
    bundle = cfg.agent_bundle
    if bundle is None:
        raise ValueError("tools_config_missing_agent_bundle")
    # A benchmark may narrow the configured routes and budget, never grant permission.
    updated = {
        pid: replace(
            prof,
            enabled=prof.enabled and profile_id in (None, "auto", pid),
            max_calls_per_run=min(prof.max_calls_per_run, max_calls),
        )
        for pid, prof in bundle.profiles.items()
    }
    return AgentFacade(
        replace(bundle, profiles=updated),
        wallet=USD8Wallet(cfg.synthesis.budget_usd8 or 0),
        pdf_rasterizer=worker.rasterize,
    )


def call_agent_transcribe(
    facade: AgentFacade,
    artifact: MediaArtifact,
    *,
    profile_id: str | None = None,
    exclude_model_families: frozenset[str] = frozenset(),
) -> tuple[Any, str, float, dict[str, Any] | None]:
    policy = SelectionPolicy(
        preferred_profile=None if profile_id in (None, "auto") else profile_id,
        exclude_model_families=exclude_model_families,
    )
    start = time.monotonic()
    resp = facade.execute("cell_transcribe", artifact, targets=("value",), constraints=policy)
    elapsed = round(time.monotonic() - start, 3)
    prov = resp.provenance.to_dict() if resp.provenance else None
    if not resp.ok or not isinstance(resp.data, dict):
        reason = resp.gaps[0] if resp.gaps else resp.status.lower()
        return None, reason, elapsed, prov
    return resp.data.get("value"), "ok", elapsed, prov


def run_agent_escalation(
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
    max_calls: int,
    profile_id: str | None = None,
    tools_config_path: Path | None = None,
) -> dict[str, Any]:
    """Persist local CPU cache and escalate bounded disputed tail via AgentFacade."""
    if type(max_calls) is not int or max_calls < 0:
        raise ValueError("invalid_max_calls")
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
    selected_tail = escalation_candidates[:max_calls]
    facade = build_agent_facade_for_benchmark(
        tools_config_path=tools_config_path,
        profile_id=profile_id,
        max_calls=len(selected_tail),
    )
    agent_rows: list[_AgentRow] = deepcopy(mode_rows["retry"])
    by_code = {r["code"]: r for r in agent_rows}
    calls_log: list[dict[str, Any]] = []
    recovered = 0
    succeeded = 0
    mode_key = "agy"
    for _, code, pdf_path, src_sha, page_no, idx, role, box, kind, ocr_pred in selected_tail:
        doc_ctrl = controls_map.get(code)
        geometry = doc_ctrl if isinstance(doc_ctrl, dict) else None
        png_bytes, size, px_box = crop_control_300dpi(pdf_path, page_no, box, geometry=geometry)
        artifact = MediaArtifact.from_image_bytes(
            png_bytes,
            size=size,
            dpi=300,
            packing_mode="cell",
            address={"code": code, "page": page_no, "role": role, "box_px_300": list(px_box), "source_sha": src_sha},
        )
        val, status, secs, prov = call_agent_transcribe(facade, artifact, profile_id=profile_id)
        if prov and prov.get("driver") == "codex":
            mode_key = "codex"
        is_correct = False
        row = by_code[code]
        if status == "ok" or (prov and prov.get("input_sha256")):
            # Failed driver attempts also consume a call. Pre-dispatch refusals do not.
            row["external_calls"] += 1
            row["seconds"] = round(row.get("seconds", 0.0) + secs, 3)
        if status == "ok":
            succeeded += 1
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
                artifact_id=artifact.artifact_id,
                status=status,
                ocr_candidate=ocr_pred,
                agent_value=val,
                correct=is_correct,
                seconds=secs,
                provenance=prov,
            )
        )
    for row in agent_rows:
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
                        pred_txt = str(item["agent_value"]) if item["agent_value"] is not None else None
                error_classes[mode_key] = error_classes.get(mode_key, Counter())
                error_classes[mode_key][_classify_error(pred_txt, gold_by_code[code][idx], st, kind=kind)] += 1
    mode_rows[mode_key] = agent_rows
    total_targets = sum(len(gold_by_code[d["code"]]) for d in pdf_docs)
    retry_pairs = sum(r["targets"].count("pair") for r in mode_rows["retry"])
    agent_pairs = sum(r["targets"].count("pair") for r in agent_rows)
    agent_wrong_addr = sum(r["address_wrong"] for r in agent_rows)
    offload = evaluate_offloading(
        OffloadMetrics(total_targets, retry_pairs, 0, total_targets - retry_pairs),
        OffloadMetrics(total_targets, agent_pairs, agent_wrong_addr, len(selected_tail)),
    )
    return dict(
        mode_key=mode_key,
        profile_id=profile_id or "auto",
        attempted=len(selected_tail),
        succeeded=succeeded,
        recovered_pairs=recovered,
        offloading=offload,
        calls=calls_log,
    )
