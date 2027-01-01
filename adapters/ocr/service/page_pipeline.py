"""Page observation pipeline preserving PageGeometryContext and single-pass rectified RGB."""

from __future__ import annotations

import logging
import subprocess
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.ocr.contracts import (
    ObservationWireCodec,
    PageGeometryContext,
    PageObservationResult,
)
from adapters.ocr.engines.registry import EngineRegistry, EslavLineRecognizer
from adapters.ocr.geometry.affine import chain, corners, decimals, inverse, pt, transform
from adapters.ocr.geometry.align import align
from adapters.ocr.geometry.dag import GAP_TRANSFORM_INVALID
from adapters.ocr.geometry.skew import GAP_ORIENTATION_AMBIGUOUS
from adapters.ocr.service.image_placements import attach_raster
from adapters.ocr.service.local_table import fits, points, table
from adapters.ocr.service.model_runtime import resolve_model_bundle, score_page_with_local_models
from adapters.ocr.service.page_prep import (
    STATUS_EMPTY_RENDER,
    STATUS_NATIVE_ONLY,
    STATUS_OCR_EMPTY,
    STATUS_OK,
    STATUS_RENDER_FAILED,
    RenderFailedError,
    ocr_prepared_page,
    prepare_page_raster,
    read,
    worker,
)

_LOG = logging.getLogger(__name__)


def build_pdf_requests(source_path: Path) -> list[dict[str, Any]]:
    """Enumerate PDF page inventory into local.observe() request dicts."""
    inv = worker.inventory(source_path)
    n_pages = int(inv.get("pages") or 0)
    reqs: list[dict[str, Any]] = []
    for pno in range(1, n_pages + 1):
        meta, _ = worker.render(source_path, pno, 72)
        geo = meta.get("geometry") or {}
        reqs.append({"page": pno, "object": geo.get("object", pno), "rotate": geo.get("rotate", 0), "images": []})
    return reqs


def crop_dims_mpt(crop: Sequence[Any] | None, unit: Any = "1") -> tuple[float, float]:
    """Compute page `(width_mpt, height_mpt)` from PDF cropbox and user unit."""
    try:
        u = float(unit)
    except (TypeError, ValueError):
        u = 1.0
    if u <= 0:
        u = 1.0
    if isinstance(crop, Sequence) and not isinstance(crop, (str, bytes)) and len(crop) == 4:
        try:
            vals = [float(v) for v in crop]
            w = abs(vals[2] - vals[0]) * u * 1000.0
            h = abs(vals[3] - vals[1]) * u * 1000.0
            if w > 0 and h > 0:
                return round(w, 2), round(h, 2)
        except (TypeError, ValueError):
            pass
    return 595000.0, 842000.0


def minimal_region(request: Mapping[str, Any], gaps: list[str], status: str) -> dict[str, Any]:
    return dict(
        kind="region",
        status=status,
        object=request["object"],
        rotate=request["rotate"],
        crop=["0", "0", "0", "0"],
        unit="1",
        glyphs=0,
        profiles={},
        gaps=gaps,
        engine=worker.BINARY,
        weights=worker.ACTIVE.model("rus").sha,
    )


def _matrix_3x3(m: Sequence[float] | None) -> tuple[tuple[float, float, float], ...]:
    if not m or len(m) != 6:
        return ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
    a, b, c, d, e, f = (float(v) for v in m)
    return ((a, c, e), (b, d, f), (0.0, 0.0, 1.0))


def _resolve_eslav_engine(registry: EngineRegistry | None) -> Any:
    if registry is not None:
        eng = registry.get("eslav_rec")
        if eng is not None and eng.spec.enabled:
            return eng
    return EslavLineRecognizer(enabled=True)


def _native_visibility_verified(request: Mapping[str, Any], meta: Mapping[str, Any]) -> bool:
    if any(item.get("page_metadata_incomplete", False) is not False for item in (request, meta)):
        return False
    if "operator_gap" in request or request.get("jbig2_lossy_substitution_risk", False) is not False:
        return False
    # Standalone render-only snapshots preserve the raw labels. Transport
    # requests and structural scans require affirmative visibility evidence.
    if "operators" not in request:
        return "method" not in request
    ops = request["operators"]
    if not isinstance(ops, dict) or ops.get("gaps", []) != []:
        return False
    warnings = (
        "hidden_oc_text_ops",
        "clip_text_ops",
        "clipped_text_ops",
        "invisible_text_ops",
        "low_contrast_text_ops",
    )
    return (
        type(ops.get("text_ops")) is int
        and ops["text_ops"] > 0
        and all(type(ops.get(key)) is int and ops[key] == 0 for key in warnings)
    )


def _guard_native(meta: dict[str, Any], request: Mapping[str, Any], gaps: list[str]) -> None:
    native = meta.get("native") or {}
    if not native.get("visible") or _native_visibility_verified(request, meta):
        return
    # The renderer cannot link individual lines to marked-content scopes.
    # Preserve the old hidden records and number appended lines in that layer.
    hidden = "\n".join(filter(None, (native.get("hidden"), native["visible"])))
    meta["native"] = dict(native, visible="", hidden=hidden)
    if "native_visibility_unresolved" not in gaps:
        gaps.append("native_visibility_unresolved")


def _append_primary_metadata(
    primary: dict[str, Any],
    preview: Any,
    request: Mapping[str, Any],
    region: dict[str, Any],
    rows: list[dict[str, Any]],
    gaps: list[str],
) -> None:
    _guard_native(primary, request, gaps)
    g = primary["geometry"]
    native = primary["native"]
    region.update(
        object=g["object"],
        rotate=g["rotate"],
        crop=[str(x) for x in g["crop"]],
        unit=str(g["unit"]),
        glyphs=len(native["glyphs"]),
    )
    if native["hidden"]:
        gaps.append("hidden_layer")
    if primary.get("suspicious_text_layer") and "suspicious_text_layer" not in gaps:
        gaps.append("suspicious_text_layer")
    for layer in ("visible", "hidden"):
        for i, text in enumerate(native[layer].splitlines()):
            if text:
                rows.append(dict(kind="native", layer=layer, number=i + 1, text=text))
    resources = {" ".join(map(str, pair)) for pair in request["images"]}
    if resources != {r["placement"]["image"] for r in primary["images"]}:
        gaps.append("different_image_sets")
    for hit in primary["images"]:
        p = hit["placement"]
        item = dict(
            kind="placement",
            image=p["image"],
            ordinal=hit["ordinal"],
            size=[hit["info"]["width"], hit["info"]["height"]],
        )
        if "structural" in hit:
            rows.append({**item, **hit["structural"]})
            continue
        try:
            steps = transform(preview[0], 72, None, hit)["placement"]
            forward = chain(*(tuple(map(float, s["forward"])) for s in steps))
            item["pdf_to_image"] = decimals(inverse(forward))
            item["pdf_mpt"] = points([pt(forward, xy) for xy in corners((0, 0, *item["size"]))])
        except (ValueError, ArithmeticError, OSError):
            gaps.append("placement_unresolved")
        rows.append(item)


def _append_words_and_lines(
    page: dict[str, Any],
    mode: str,
    rows: list[dict[str, Any]],
    readings: dict[str, list[Any]],
    region: dict[str, Any],
    gaps: list[str],
) -> None:
    region["profiles"][mode] = dict(
        dpi=page["dpi"],
        correction=page["correction_cw"],
        inverse=decimals(page["inverse"]),
        psm=3 if mode == "prepared" else 6,
    )
    first = len(rows)
    words = readings[mode] = []
    lines: dict[tuple[Any, Any, Any], list[int]] = defaultdict(list)
    for word in page["words"]:
        if not word["text"].strip():
            continue
        row = len(rows) + 1
        rows.append(
            dict(
                kind="word",
                profile=mode,
                text=word["text"],
                px=word["quad"],
                confidence=str(word["confidence"]),
                pdf_mpt=points(word["pdf_pt"]),
            )
        )
        lines[word["block"], word["paragraph"], word["line"]].append(row)
        words.append((row, word))
    for (block, paragraph, line), ids in lines.items():
        rows.append(dict(kind="line", profile=mode, block=block, paragraph=paragraph, line=line, words=ids))
    if not fits(rows):
        del rows[first:]
        del readings[mode], region["profiles"][mode]
        gaps.append(mode + "_limit")
        return
    if page["native"]["visible"] and page["images"]:
        text = "\n".join(" ".join(rows[i - 1]["text"] for i in ids) for ids in lines.values())
        if align(page["native"]["visible"], text) is None:
            gaps.append(mode + "_layers_unresolved")


def _prepared_details(
    page: dict[str, Any], primary_rectified: Any, rows: list[dict[str, Any]], eslav_engine: Any
) -> None:
    seal_inv = page.get("page_inverse") or page.get("inverse")
    for seal in page.get("seal_candidates") or ():
        if seal_inv is not None:
            rows.append(
                dict(
                    kind="seal",
                    pdf_mpt=points([pt(seal_inv, p) for p in corners(seal.bbox)]),
                    chromatic_ratio=round(float(seal.chromatic_ratio), 6),
                    confidence=round(float(seal.confidence), 4),
                )
            )
    if page.get("words") is not None:
        from adapters.ocr.service.sparse_fallback import supplement_sparse_page_words

        if primary_rectified is not None and not page.get("scale_verified") and len(page["words"]) < 12:
            page["words"] = supplement_sparse_page_words(
                primary_rectified,
                page["words"],
                page["inverse"],
                eslav_engine=eslav_engine,
                pure_vector_no_text=bool(page.get("pure_vector_no_text")),
                native_visible=str((page.get("native") or {}).get("visible") or ""),
                suspicious_text_layer=bool(page.get("suspicious_text_layer")),
            )


def _run_page_modes(
    path: Path,
    n: int,
    preview: Any,
    request: Mapping[str, Any],
    region: dict[str, Any],
    rows: list[dict[str, Any]],
    readings: dict[str, list[Any]],
    gaps: list[str],
    *,
    eslav_engine: Any = None,
) -> tuple[dict[str, Any] | None, Any, Any, bool]:
    """Prepare the raster once and run `prepared` + `ocr` profiles without duplicating Branch A/B."""
    primary = primary_rectified = primary_rgb = shared_prep = None
    saw_render_failed = False

    for mode in ("prepared", "ocr"):
        try:
            if mode == "prepared":
                shared_prep, early = prepare_page_raster(path, n, "prepared", preview)
                if early is not None:
                    page = early
                elif shared_prep is not None:
                    page = ocr_prepared_page(shared_prep, "prepared", paragraphs=True)
                else:
                    raise RuntimeError("prepare_page_raster_missing_output")
            elif shared_prep is not None:
                # Reuse single-pass rectified page directly (eliminates duplicate Branch A/B/skew/remap).
                page = ocr_prepared_page(shared_prep, "ocr", paragraphs=True)
            else:
                if (
                    primary is not None
                    and primary.get("correction_cw") is not None
                    and isinstance(preview[0], dict)
                    and "volume_consensus_cw" not in preview[0]
                ):
                    preview[0]["volume_consensus_cw"] = primary["correction_cw"]
                page = read(path, n, "ocr", preview)
        except RenderFailedError:
            saw_render_failed = True
            gaps.append(mode + "_render_failed")
            continue
        except (ValueError, RuntimeError, OSError, TimeoutError, subprocess.TimeoutExpired):
            gaps.append(mode + "_unavailable")
            continue

        g = page["geometry"]
        worker.require(g["object"] == request["object"] and g["rotate"] == request["rotate"], "identity")
        if primary is None:
            primary_rectified = page.pop("_rectified_img", None)
            primary_rgb = page.pop("_rectified_rgb", None)
            primary = page
            _append_primary_metadata(primary, preview, request, region, rows, gaps)
        else:
            page.pop("_rectified_img", None)
            page.pop("_rectified_rgb", None)
        if page.get("scale_conflict"):
            gaps.append("prepared_layers_unresolved")
            break
        if (
            mode == "ocr"
            and primary.get("scale_verified")
            and ([w["text"] for w in primary["words"]] != [w["text"] for w in page["words"]])
        ):
            gaps.append("ocr_layers_unresolved")
            break
        if page["inverse"] is None:
            break
        if page["correction_cw"] is None:
            gaps.append(GAP_ORIENTATION_AMBIGUOUS)
        if (
            isinstance(page.get("transform_dag"), dict)
            and (page["transform_dag"].get("roundtrip") or {}).get("valid") is False
            and GAP_TRANSFORM_INVALID not in gaps
        ):
            gaps.append(GAP_TRANSFORM_INVALID)
        if mode == "prepared":
            _prepared_details(page, primary_rectified, rows, eslav_engine)
        _append_words_and_lines(page, mode, rows, readings, region, gaps)
    return primary, primary_rectified, primary_rgb, saw_render_failed


def _resolve_region_status(primary: dict[str, Any], readings: Mapping[str, list[Any]], gaps: list[str]) -> str:
    p_status = primary.get("status", STATUS_OK)
    if primary.get("scale_conflict"):
        return STATUS_OCR_EMPTY
    if p_status == STATUS_EMPTY_RENDER:
        gaps.append("empty_render")
        return STATUS_EMPTY_RENDER
    if p_status == STATUS_NATIVE_ONLY:
        return STATUS_NATIVE_ONLY
    if not any(readings.values()):
        if primary.get("pure_vector_no_text") is True:
            return STATUS_NATIVE_ONLY
        gaps.append("ocr_empty")
        return STATUS_OCR_EMPTY
    return STATUS_OK


def _build_geometry_context(n: int, primary: dict[str, Any]) -> PageGeometryContext:
    raw_sz = tuple(primary.get("raw_size") or (0, 0))
    rect_sz = tuple(primary.get("rectified_size") or raw_sz)
    dag = primary.get("transform_dag") or {}
    return PageGeometryContext(
        page_num=int(n),
        raw_size=(int(raw_sz[0]), int(raw_sz[1])),
        rectified_size=(int(rect_sz[0]), int(rect_sz[1])),
        dpi=int(primary.get("dpi") or 300),
        skew_deg=float(primary.get("skew_deg") or 0.0),
        quadrant_cw=int(primary.get("correction_cw") or 0),
        fused_matrix=_matrix_3x3(primary.get("fused_m")),
        inverse_matrix=_matrix_3x3(primary.get("inverse")),
        evidence_rgb_sha256=str((primary.get("branch_a") or {}).get("evidence_rgb_sha256") or ""),
        transform_dag_sha=str(dag.get("sha256") or ""),
    )


def _attach_structure(meta: dict[str, Any], request: Mapping[str, Any], gaps: list[str]) -> None:
    for key in ("operator_gap", "jbig2_lossy_substitution_risk", "page_metadata_incomplete", "volume_consensus_cw"):
        if key in request:
            meta[key] = request[key]
    if "operators" in request:
        meta["operators"] = request["operators"]
        attach_raster(meta, request, gaps)
    if "method" in request or "operators" in request:
        resources = {" ".join(map(str, pair)) for pair in request.get("images", [])}
        if not isinstance(request.get("operators"), dict) or resources != {
            r["placement"]["image"] for r in meta.get("raster", [])
        }:
            meta["page_metadata_incomplete"] = True
    _guard_native(meta, request, gaps)


def _render_failure(request: Mapping[str, Any], gaps: list[str]) -> PageObservationResult:
    gaps.append("render_failed")
    region = minimal_region(request, gaps, STATUS_RENDER_FAILED)
    return PageObservationResult((region,), status=STATUS_RENDER_FAILED)


def observe_page(
    path: Path,
    request: Mapping[str, Any],
    *,
    registry: EngineRegistry | None = None,
    retain_rectified_rgb: bool = False,
    wire_version: int = 2,
    model_bundle: Any = None,
    registry_root: Path | str | None = None,
    model_load_policy: Any = None,
) -> PageObservationResult:
    """Observe a single PDF page preserving PageGeometryContext and optional rectified RGB."""
    n = request["page"]
    info = worker.inventory(path)
    worker.require(1 <= n <= info["pages"] == info.get("renderer", info.get("poppler")), "page count")
    gaps = list(info["gaps"])
    region: dict[str, Any] = dict(
        kind="region", gaps=gaps, profiles={}, engine=worker.BINARY, weights=worker.ACTIVE.model("rus").sha
    )
    rows: list[dict[str, Any]] = [region]
    readings: dict[str, list[Any]] = {}
    try:
        preview = worker.render(path, n, 72)
    except (ValueError, RuntimeError, OSError, TimeoutError, subprocess.TimeoutExpired):
        return _render_failure(request, gaps)
    if isinstance(preview[0], dict):
        _attach_structure(preview[0], request, gaps)
        if retain_rectified_rgb:
            preview[0]["retain_rectified_rgb"] = True

    eslav_eng = _resolve_eslav_engine(registry)
    eff_bundle = resolve_model_bundle(model_bundle, registry_root, model_load_policy)
    primary, primary_rectified, primary_rgb, saw_render_failed = _run_page_modes(
        path, n, preview, request, region, rows, readings, gaps, eslav_engine=eslav_eng
    )
    if primary is None and saw_render_failed:
        return _render_failure(request, gaps)
    worker.require(primary is not None, "no engine")
    if primary is None:
        raise RuntimeError("no engine")
    region["status"] = _resolve_region_status(primary, readings, gaps)

    if "prepared" in readings and primary["correction_cw"] is not None:
        try:
            extra = table(
                path,
                n,
                primary,
                readings,
                rows,
                rectified_img=primary_rectified,
                eslav_engine=eslav_eng,
                operators=request.get("operators"),
                model_bundle=eff_bundle,
                registry_root=None,
                model_load_policy=None,
            )
            if fits(rows + extra):
                for mode in {w["profile"] for w in extra if w["kind"] == "word"}:
                    region["profiles"][mode] = dict(correction=primary["correction_cw"], basis="cell_attempt")
                rows.extend(extra)
            else:
                gaps.append("table_limit")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            gaps.append("table_unavailable")
        except Exception:
            # Isolate table plugins without reporting their inputs or exception text.
            _LOG.error("ocr stage=table reason=internal_error")
            gaps.append("internal_error")
    # Tesseract, sparse supplements and retries supply word percentages.
    # A value of one means one percent here, including for critic inputs.
    rows = ObservationWireCodec.local_word_fractions(rows)
    score_page_with_local_models(
        rows,
        region,
        rectified_img=primary_rectified,
        model_bundle=eff_bundle,
        registry=registry,
    )
    encoded = ObservationWireCodec.encode_records(rows, version=wire_version)
    geom = _build_geometry_context(n, primary)
    return PageObservationResult(
        tuple(encoded),
        geometry=geom,
        rectified_rgb=primary_rgb,
        seals=tuple(primary.get("seal_candidates") or ()),
        status=region["status"],
    )


__all__ = ["build_pdf_requests", "crop_dims_mpt", "minimal_region", "observe_page"]
