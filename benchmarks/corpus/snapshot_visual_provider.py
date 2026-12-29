"""Config-driven visual page synthesis via AgentFacade + MediaArtifact (zero provider crutches)."""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from adapters.ocr.engines import worker
from adapters.ocr.engines.tools_config import ToolsConfig
from adapters.providers import AgentFacade, MediaArtifact, SelectionPolicy
from benchmarks.corpus.core import ROOT
from tools.eval.silver_to_gold import SilverToGoldPipeline

VISUAL_CACHE_DIR = ROOT / "target/reports/visual-cache"
DEFAULT_TOOLS_CONFIG = ROOT / "deploy/tools.example.json"
_VALID_STATE = ("present", "zero", "empty", "absent", "gap")
_FACTOR_RE = re.compile(r"^-?[0-9]+(?:\.[0-9]+)?$")
_PCT_RE = re.compile(r"^\s*(-?[0-9]+(?:[.,][0-9]+)?)\s*%\s*$")


def _crop_dims_mpt(crop: list[Any] | None, unit: Any = "1") -> tuple[float, float]:
    try:
        u = float(unit or 1.0)
        if not crop or len(crop) != 4:
            return 595000.0, 842000.0
        x0, y0, x1, y1 = (float(v) for v in crop)
        w = abs(x1 - x0) * u * 1000.0
        h = abs(y1 - y0) * u * 1000.0
        if w > 0 and h > 0:
            return round(w, 2), round(h, 2)
    except (TypeError, ValueError):
        pass
    return 595000.0, 842000.0


def _normalize_factor(raw: str) -> str | None:
    s = str(raw).strip().replace(",", ".")
    if _FACTOR_RE.fullmatch(s):
        return s
    m = _PCT_RE.fullmatch(str(raw))
    if m:
        return m.group(1).replace(",", ".")
    return None


def _page_geometry(source_path: Path, fmt: str, page_no: int) -> tuple[float, float, int]:
    if fmt == "jpg":
        from PIL import Image

        with Image.open(source_path) as im:
            return round(im.width * 1000.0, 2), round(im.height * 1000.0, 2), 0
    meta72, _ = worker.render(source_path, page_no, 72)
    geo = meta72.get("geometry") or {}
    w_mpt, h_mpt = _crop_dims_mpt(geo.get("crop"), geo.get("unit", "1"))
    rot = int(geo.get("rotate") or 0) % 360
    return w_mpt, h_mpt, rot if rot in (0, 90, 180, 270) else 0


def _build_facade(
    *,
    tools_config_path: Path | None,
    profile_id: str | None,
    model_override: str | None,
    timeout_s: int,
    max_calls: int,
) -> AgentFacade:
    cfg_path = tools_config_path or DEFAULT_TOOLS_CONFIG
    tools_cfg = ToolsConfig.from_file(cfg_path)
    bundle = tools_cfg.agent_bundle
    if bundle is None:
        raise ValueError("tools_config_missing_agent_bundle")

    # Enable requested profile(s) in memory for explicit benchmark synthesis runs.
    updated_profiles = dict(bundle.profiles)
    targets = [profile_id] if (profile_id and profile_id != "auto") else list(updated_profiles)
    for pid in targets:
        if pid not in updated_profiles:
            continue
        prof = updated_profiles[pid]
        if prof.profile_id in bundle.disabled_tools or prof.driver in bundle.disabled_tools:
            continue
        changes: dict[str, Any] = {
            "enabled": True,
            "timeout_s": max(prof.timeout_s, float(timeout_s)),
            "max_calls_per_run": max(prof.max_calls_per_run, max_calls),
        }
        if model_override:
            changes["model"] = model_override
        if prof.kind == "cli" and prof.auth_home is None:
            changes["auth_home"] = str(Path.home())
        updated_profiles[pid] = replace(prof, **changes)

    eff_bundle = replace(bundle, profiles=updated_profiles, agent_grant=True)
    return AgentFacade(eff_bundle, pdf_rasterizer=worker.rasterize)


def _page_payload_to_snapshot_page(
    payload: Mapping[str, Any],
    *,
    page_no: int,
    w_mpt: float,
    h_mpt: float,
    rot: int,
) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = []
    for idx, raw_b in enumerate(payload.get("blocks") or [], 1):
        norm = raw_b.get("bbox_norm") or [0.0, 0.0, 1.0, 1.0]
        x0 = max(0.0, min(1.0, float(norm[0]))) * w_mpt
        y0 = max(0.0, min(1.0, float(norm[1]))) * h_mpt
        x1 = max(x0, min(1.0, float(norm[2])) * w_mpt)
        y1 = max(y0, min(1.0, float(norm[3])) * h_mpt)
        bb = [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]
        blk: dict[str, Any] = {
            "block_id": f"p{page_no}:b{idx}",
            "role": str(raw_b.get("role") or "paragraph"),
            "bbox": bb,
            "pdf_mpt": bb,
            "text": str(raw_b.get("text") or ""),
            "visibility": str(raw_b.get("visibility") or "visible"),
            "criticality": str(raw_b.get("criticality") or "normal"),
            "address_ref": f"page:{page_no}:block:{idx}",
        }
        if raw_b.get("value_state") in _VALID_STATE:
            blk["value_state"] = str(raw_b["value_state"])
        tbl = raw_b.get("table")
        if isinstance(tbl, dict) and isinstance(tbl.get("cells"), list):
            clean_cells: list[dict[str, Any]] = []
            seen_rc: set[tuple[int, int]] = set()
            max_r = int(tbl.get("rows") or 0)
            max_c = int(tbl.get("cols") or 0)
            for c in tbl["cells"]:
                rr, cc = int(c["row"]), int(c["col"])
                if (rr, cc) in seen_rc:
                    continue
                seen_rc.add((rr, cc))
                max_r = max(max_r, rr + 1)
                max_c = max(max_c, cc + 1)
                cell_obj: dict[str, Any] = {
                    "row": rr,
                    "col": cc,
                    "text": str(c.get("text") or ""),
                    "address_ref": f"page:{page_no}:block:{idx}:r{rr}c{cc}",
                }
                if int(c.get("rowspan") or 1) > 1:
                    cell_obj["rowspan"] = int(c["rowspan"])
                if int(c.get("colspan") or 1) > 1:
                    cell_obj["colspan"] = int(c["colspan"])
                if c.get("critical") is True:
                    cell_obj["critical"] = True
                if c.get("value_state") in _VALID_STATE:
                    cell_obj["value_state"] = str(c["value_state"])
                clean_cells.append(cell_obj)
            blk["table"] = {"rows": max_r, "cols": max_c, "cells": clean_cells}
        blocks.append(blk)

    page_obj: dict[str, Any] = {
        "page": page_no,
        "width_mpt": w_mpt,
        "height_mpt": h_mpt,
        "rotation": rot,
        "blocks": blocks,
    }
    raw_mods = payload.get("global_modifiers")
    if isinstance(raw_mods, list) and raw_mods:
        norm_mods: list[dict[str, Any]] = []
        for m in raw_mods:
            if not isinstance(m, dict) or not m.get("kind") or not m.get("scope"):
                continue
            factor = _normalize_factor(str(m.get("factor") or ""))
            if factor is None:
                continue
            entry: dict[str, Any] = {
                "kind": str(m["kind"])[:64],
                "factor": factor,
                "scope": str(m["scope"])[:160],
            }
            if m.get("text"):
                entry["text"] = str(m["text"])
            norm_mods.append(entry)
        if norm_mods:
            page_obj["global_modifiers"] = norm_mods
    return page_obj


def _load_valid_cache_entry(cache_file: Path, expected_sha: str) -> dict[str, Any] | None:
    if not cache_file.is_file():
        return None
    try:
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(cached, dict):
        return None
    payload = cached.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("blocks"), list):
        return None
    cached_sha = cached.get("source_sha")
    if cached_sha is not None and str(cached_sha) != expected_sha:
        return None
    return cached


def synthesize_visual_with_provider(
    doc_meta: Mapping[str, Any],
    source_path: Path,
    *,
    profile_id: str = "auto",
    model: str | None = None,
    tools_config_path: Path | None = None,
    exclude_model_families: frozenset[str] = frozenset(),
    cache_dir: Path = VISUAL_CACHE_DIR,
    timeout_s: int = 240,
    page_workers: int = 1,
) -> dict[str, Any]:
    """Full visual synthesis via AgentFacade + honest silver status (human sign-off required)."""
    code = str(doc_meta["code"])
    fmt = str(doc_meta["format"]).lower()
    expected_sha = str(doc_meta["sha"])
    if hashlib.sha256(source_path.read_bytes()).hexdigest() != expected_sha:
        raise ValueError(f"source_sha_mismatch:{code}")

    eff_profile = None if profile_id == "auto" else profile_id
    cache_ns = profile_id or "auto"
    ns_cache = cache_dir / cache_ns
    ns_cache.mkdir(parents=True, exist_ok=True)
    n_pages = 1 if fmt == "jpg" else int(worker.inventory(source_path).get("pages") or 0)
    if n_pages <= 0:
        raise ValueError(f"visual_zero_pages:{code}")

    geoms = {pno: _page_geometry(source_path, fmt, pno) for pno in range(1, n_pages + 1)}
    results: dict[int, dict[str, Any]] = {}
    pending: list[tuple[int, Path]] = []
    for pno in range(1, n_pages + 1):
        cache_file = ns_cache / f"{code}_p{pno}.json"
        cached = _load_valid_cache_entry(cache_file, expected_sha)
        if cached is not None:
            results[pno] = cached
        else:
            pending.append((pno, cache_file))

    if pending:
        facade = _build_facade(
            tools_config_path=tools_config_path,
            profile_id=eff_profile,
            model_override=model,
            timeout_s=timeout_s,
            max_calls=max(64, len(pending) + 4),
        )
        policy = SelectionPolicy(
            preferred_profile=eff_profile,
            exclude_model_families=exclude_model_families,
        )

        def _fetch(item: tuple[int, Path]) -> tuple[int, dict[str, Any]]:
            pno, cache_file = item
            addr = {"code": code, "page": pno, "total_pages": n_pages}
            artifact = (
                MediaArtifact.from_image_path(source_path, address=addr)
                if fmt == "jpg"
                else MediaArtifact.from_pdf_page(source_path, page_no=pno, address=addr)
            )
            resp = facade.execute(
                "visual_page_extract",
                artifact,
                variables={"doc_code": code, "page_no": pno, "total_pages": n_pages},
                constraints=policy,
            )
            if not resp.ok or resp.data is None:
                meta = resp.raw_meta or {}
                parts: list[str] = []
                for key in ("stderr_excerpt", "error_detail"):
                    val = " ".join(str(meta.get(key) or "").split())[:200]
                    if val:
                        parts.append(f"{key}={val}")
                detail = f":{';'.join(parts)}" if parts else ""
                raise RuntimeError(f"visual_extract_failed:{code}:p{pno}:{resp.status}:{','.join(resp.gaps)}{detail}")
            prov_dict = resp.provenance.to_dict() if resp.provenance else {}
            cached = {
                "source_sha": expected_sha,
                "payload": resp.data,
                "seconds": round(prov_dict.get("latency_ms", 0) / 1000.0, 3),
                "model": prov_dict.get("reported_model") or prov_dict.get("model") or cache_ns,
                "provenance": prov_dict,
            }
            tmp_file = cache_file.with_suffix(".json.tmp")
            tmp_file.write_text(json.dumps(cached, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_file.replace(cache_file)
            print(f"    cached {cache_ns}:{code} p{pno}/{n_pages} ({cached['seconds']}s)", flush=True)
            return pno, cached

        eff_workers = max(1, min(page_workers, len(pending)))
        if eff_workers <= 1:
            for item in pending:
                pno, cached = _fetch(item)
                results[pno] = cached
        else:
            with ThreadPoolExecutor(max_workers=eff_workers) as pool:
                futs = [pool.submit(_fetch, item) for item in pending]
                for fut in as_completed(futs):
                    pno, cached = fut.result()
                    results[pno] = cached

    pages = [
        _page_payload_to_snapshot_page(results[pno]["payload"], page_no=pno, w_mpt=geoms[pno][0], h_mpt=geoms[pno][1], rot=geoms[pno][2])
        for pno in range(1, n_pages + 1)
    ]
    if len(pages) != n_pages:
        raise RuntimeError(f"visual_page_count_mismatch:{code}:{len(pages)}:{n_pages}")
    last_prov = results[n_pages].get("provenance") if n_pages else {}
    used_model = str((last_prov or {}).get("model") or results[n_pages]["model"]) if n_pages else cache_ns

    pipeline = SilverToGoldPipeline()
    silver = pipeline.build_silver(
        snapshot_id=code,
        source_sha=expected_sha,
        family_id=str(doc_meta["family"]),
        cohort="validation",
        pages=pages,
        generator=f"agent-facade/{cache_ns}",
        model=used_model,
        generator_mode="vlm",
    )
    silver["provenance"]["agent_provenance"] = last_prov or {}
    return pipeline.promote(silver, require_human_approval=True)
