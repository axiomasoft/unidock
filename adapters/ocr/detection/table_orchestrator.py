"""Plugin-based multi-channel table detection orchestrator (`tsr-grid/1`)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

from adapters.ocr.contracts.evidence import EvidenceBundle
from adapters.ocr.detection.borderless import detect_borderless_grid as detect_borderless_grid
from adapters.ocr.detection.channels.cv_lines import CV_MAX_COLS, CV_MAX_ROWS
from adapters.ocr.detection.channels.registry import (
    BorderlessWhitespaceDetector,
    ChannelDetectionInput,
    ChannelDetector,
    ChannelDetectorRegistry,
    ChannelEvidence,
    CvMorphLineDetector,
    NeuralTsrDetector,
    VectorChannelDetector,
    default_channel_registry,
)
from adapters.ocr.detection.channels.vector_channel import vector_prob_grid
from adapters.ocr.detection.config import CvLinePolicy
from adapters.ocr.detection.config import QualityGatePolicy as QualityGatePolicy
from adapters.ocr.detection.filters import (
    GridFilterPipeline,
    is_outer_drawing_frame,
    passes_table_quality_gate,
    ruled_component_tables,
)
from adapters.ocr.detection.filters import (
    passes_borderless_row_density as passes_borderless_row_density,
)
from adapters.ocr.detection.ink_assign import Token, assign_tokens_ink_aware
from adapters.ocr.detection.milp.milp_tiling import (
    FusionWeights,
    fuse_axes,
    score_grid_edges,
    solve_rectangular_tiling,
)
from adapters.ocr.detection.table_grid_builders import (
    MAX_NESTED_DEPTH,
    _assemble_tsr_grid_doc,
    _build_grid_cells,
    _materialize_cells_with_nesting,
    _resolve_page_bounds,
    detect_borderless_band,
)
from adapters.ocr.detection.tsr_tatr import (
    ArchetypeConfig,
    TsrOnnxRuntime,
    classify_archetype,
    split_merged_tables,
)
from adapters.ocr.geometry.tiling import to_pdf_mpt
from adapters.ocr.verification.grid_verifier import build_cell_address as build_cell_address
from adapters.ocr.verification.grid_verifier import verify_tsr_grid

_DEFAULT_FUSION_WEIGHTS = FusionWeights()
_DEFAULT_ARCHETYPE_CONFIG = ArchetypeConfig()
_DEFAULT_CV_LINE_POLICY = CvLinePolicy()
_DEFAULT_GRID_FILTER_PIPELINE = GridFilterPipeline()


def recognize_table_grid(
    *,
    page: int = 1,
    table_id: str = "t0",
    image: Image.Image | None = None,
    tokens: Sequence[Token] = (),
    operators: dict[str, Any] | None = None,
    dpi: int = 300,
    table_box: Sequence[float] | None = None,
    page_size_px: Sequence[float] | None = None,
    curved: bool = False,
    tsr_runtime: TsrOnnxRuntime | None = None,
    tsr_runner: Callable[..., dict[str, Any]] | None = None,
    fusion_weights: FusionWeights = _DEFAULT_FUSION_WEIGHTS,
    archetype_config: ArchetypeConfig = _DEFAULT_ARCHETYPE_CONFIG,
    highspy_module: Any | None = None,
    force_milp_timeout: bool = False,
    address_base: dict[str, Any] | None = None,
    table_path: Sequence[str] | None = None,
    nested_depth: int = 0,
    nested_extractor: Callable[[dict[str, Any], Sequence[Token], int], list[dict[str, Any]]] | None = None,
    pdf_to_px: Callable[[float, float], tuple[float, float]] | None = None,
    crop_box: Sequence[float] | None = None,
    explicit_x_axes: Sequence[float] = (),
    explicit_y_axes: Sequence[float] = (),
    channel_registry: ChannelDetectorRegistry | None = None,
) -> tuple[dict[str, Any], list[EvidenceBundle]]:
    """Run the pluggable multi-channel hybrid TSR pipeline and return a verified `tsr-grid/1` document."""
    if nested_depth > MAX_NESTED_DEPTH:
        raise ValueError(f"nested_depth_exceeded:{nested_depth}")
    reg = channel_registry or default_channel_registry()
    gaps: list[str] = []
    bundles: list[EvidenceBundle] = []
    path_seq = list(table_path) if table_path else [table_id]
    pw, ph = _resolve_page_bounds(image, page_size_px, tokens)
    box = (
        (float(table_box[0]), float(table_box[1]), float(table_box[2]), float(table_box[3]))
        if table_box is not None
        else (0.0, 0.0, pw, ph)
    )
    base_inp = ChannelDetectionInput(
        image=image,
        tokens=tokens,
        operators=operators,
        dpi=dpi,
        table_box=box,
        curved=curved,
        pdf_to_px=pdf_to_px,
        crop_box=crop_box,
        tsr_runtime=tsr_runtime,
        tsr_runner=tsr_runner,
    )
    ev_vec = reg.get("vector").detect(base_inp)
    ev_cv = reg.get("cv_lsd").detect(base_inp)
    y_seed = ev_vec.y_axes or ev_cv.y_axes
    ev_tsr = reg.get("tsr_onnx").detect(
        ChannelDetectionInput(
            **{**base_inp.__dict__, "row_bounds": tuple((a, b) for a, b in zip(y_seed, y_seed[1:], strict=False))}
        )
    )
    if ev_tsr.gap:
        gaps.append(ev_tsr.gap)
    vec_obs = ev_vec.status == "ok"
    ev_bl = (
        reg.get("borderless").detect(base_inp)
        if (not vec_obs and len(ev_cv.x_axes) < 2)
        else ChannelEvidence("borderless", "skipped", meta={"rivers_count": 0, "passed_alignment_test": False})
    )

    n_rows_est = max(1, len(ev_vec.y_axes or ev_cv.y_axes or ev_tsr.y_axes or ev_bl.y_axes) - 1)
    x_axes = fuse_axes(
        [*ev_vec.x_axes, *explicit_x_axes],
        ev_cv.x_axes,
        ev_tsr.x_axes,
        ev_bl.x_axes,
        axis_kind="x",
        tokens=tokens,
        dpi=dpi,
        n_rows=n_rows_est,
    )
    y_axes = fuse_axes(
        [*ev_vec.y_axes, *explicit_y_axes],
        ev_cv.y_axes,
        ev_tsr.y_axes,
        ev_bl.y_axes,
        axis_kind="y",
        tokens=tokens,
        dpi=dpi,
        n_rows=n_rows_est,
    )
    x_axes = x_axes if len(x_axes) >= 2 else [box[0], max(box[0] + 20.0, box[2])]
    y_axes = y_axes if len(y_axes) >= 2 else [box[1], max(box[1] + 20.0, box[3])]

    vec_h, vec_v = vector_prob_grid(ev_vec.segments, x_axes, y_axes) if vec_obs else (None, None)
    h_s, v_s = score_grid_edges(
        x_axes,
        y_axes,
        vec_h_probs=vec_h,
        vec_v_probs=vec_v,
        vec_observed=vec_obs,
        cv_h_probs=ev_cv.h_probs,
        cv_v_probs=ev_cv.v_probs,
        tsr_h_probs=ev_tsr.h_probs,
        tsr_v_probs=ev_tsr.v_probs,
        ws_h_probs=ev_bl.h_probs,
        ws_v_probs=ev_bl.v_probs,
        tokens=tokens,
        weights=fusion_weights,
    )
    tiling = solve_rectangular_tiling(
        h_s, v_s, gamma_cont=fusion_weights.gamma_cont, highspy_module=highspy_module, force_timeout=force_milp_timeout
    )
    if tiling.degraded_grid:
        gaps.append("degraded_grid")

    px_to_pt = 72.0 / max(dpi, 1)
    x_mpt, y_mpt = [to_pdf_mpt(x * px_to_pt) for x in x_axes], [to_pdf_mpt(y * px_to_pt) for y in y_axes]
    raw_cells = _build_grid_cells(
        tiling, x_axes, y_axes, x_mpt, y_mpt, table_id=table_id, path_seq=path_seq, address_base=address_base
    )
    ares = assign_tokens_ink_aware(
        raw_cells,
        tokens,
        h_wall_strength=tiling.h_edges,
        v_wall_strength=tiling.v_edges,
        x_axes=x_axes,
        y_axes=y_axes,
        page_image=image,
        dpi=dpi,
        address_base=address_base,
    )
    bundles.extend(ares.evidence_bundles)
    cells_out = _materialize_cells_with_nesting(
        raw_cells, ares, nested_extractor=nested_extractor, nested_depth=nested_depth, gaps=gaps
    )

    n_rows_f, n_cols_f = len(y_axes) - 1, len(x_axes) - 1
    archetype = classify_archetype(
        (x_axes[0], y_axes[0], x_axes[-1], y_axes[-1]),
        (pw, ph),
        dpi=dpi,
        rows=n_rows_f,
        cols=n_cols_f,
        token_density=len(tokens) / max(1, n_rows_f * n_cols_f),
        has_border=vec_obs or ev_cv.status == "ok",
        is_bottom_zone=y_axes[0] >= 0.75 * ph,
        config=archetype_config,
    )
    doc = _assemble_tsr_grid_doc(
        page=page,
        table_id=table_id,
        archetype=archetype,
        dpi=dpi,
        x_axes=x_axes,
        y_axes=y_axes,
        x_mpt=x_mpt,
        y_mpt=y_mpt,
        ev_vec=ev_vec,
        ev_cv=ev_cv,
        ev_tsr=ev_tsr,
        ev_bl=ev_bl,
        tiling=tiling,
        nested_depth=nested_depth,
        cells_out=cells_out,
        ares=ares,
        gaps=gaps,
    )
    rep = verify_tsr_grid(
        doc,
        input_token_ids=[sid for t in tokens for sid in t.all_ids()],
        token_boxes=[t.box for t in tokens],
        table_image=image,
        dpi=dpi,
        address_base=address_base,
    )
    bundles.extend(rep.evidence_bundles)
    return doc, bundles


def recognize_page_tables(
    page_box: Sequence[float],
    segments: Sequence[Any],
    tokens: Sequence[Token],
    *,
    page: int = 1,
    dpi: int = 300,
    gap_factor: float = 2.0,
    **kwargs: Any,
):
    """Split a page into distinct table regions via XY-Cut++ and recognize each as `tsr-grid/1`."""
    out = []
    for idx, rbox in enumerate(split_merged_tables(page_box, segments, tokens, gap_factor=gap_factor)):
        rtoks = [
            t for t in tokens if t.box[2] > rbox[0] and t.box[0] < rbox[2] and t.box[3] > rbox[1] and t.box[1] < rbox[3]
        ]
        out.append(
            recognize_table_grid(
                page=page,
                table_id=f"p{page}-t{idx}",
                table_box=rbox,
                page_size_px=page_box[2:],
                tokens=rtoks,
                dpi=dpi,
                **kwargs,
            )
        )
    return out


@dataclass(frozen=True)
class TableDetectionOrchestrator:
    """Single entry point unifying pluggable Channels A/B/C, borderless, GridFilterPipeline, and verify_tsr_grid."""

    cv_policy: CvLinePolicy = CvLinePolicy()
    filter_pipeline: GridFilterPipeline = GridFilterPipeline()
    fusion_weights: FusionWeights = FusionWeights()
    channel_registry: ChannelDetectorRegistry = field(default_factory=default_channel_registry)

    @classmethod
    def from_model_bundle(
        cls,
        model_bundle: Any,
        *,
        cv_policy: CvLinePolicy = _DEFAULT_CV_LINE_POLICY,
        filter_pipeline: GridFilterPipeline = _DEFAULT_GRID_FILTER_PIPELINE,
        channel_registry: ChannelDetectorRegistry | None = None,
    ) -> TableDetectionOrchestrator:
        """Build an orchestrator using verified `tsr_edge_model` weights when present in `model_bundle`."""
        tsr_model = getattr(model_bundle, "tsr_edge_model", None) if model_bundle is not None else None
        fw = FusionWeights.from_tsr_edge_model(tsr_model) if tsr_model is not None else FusionWeights()
        return cls(
            cv_policy=cv_policy,
            filter_pipeline=filter_pipeline,
            fusion_weights=fw,
            channel_registry=channel_registry or default_channel_registry(),
        )

    def detect_multi(
        self,
        image: Image.Image,
        *,
        tokens: Sequence[Any] = (),
        operators: dict[str, Any] | None = None,
        dpi: int = 300,
        pdf_to_px: Callable[[float, float], tuple[float, float]] | None = None,
        crop_box: Sequence[float] | None = None,
    ) -> list[tuple[Any, ...]]:
        """Detect one or more verified tables on a rectified page image."""
        inp = ChannelDetectionInput(
            image=image,
            tokens=tokens,
            operators=operators,
            dpi=dpi,
            table_box=(0.0, 0.0, float(image.width), float(image.height)),
            pdf_to_px=pdf_to_px,
            crop_box=crop_box,
            cv_policy=self.cv_policy,
        )
        ev_vec = self.channel_registry.get("vector").detect(inp)
        ev_full = self.channel_registry.get("cv_lsd").detect(inp).meta["cv_evidence"]
        comp_tables = ruled_component_tables(
            ev_full,
            image.width,
            image.height,
            tokens,
            pipeline=self.filter_pipeline,
            fusion_weights=self.fusion_weights,
        )
        if comp_tables:
            return comp_tables

        xs, ys = [round(x) for x in ev_full.x_axes], [round(y) for y in ev_full.y_axes]
        no_ruled = not (2 <= len(xs) <= CV_MAX_COLS and 2 <= len(ys) <= CV_MAX_ROWS)
        is_frame = (not no_ruled) and is_outer_drawing_frame(xs, ys, image.width, image.height)
        if no_ruled or is_frame:
            if ev_vec.status == "ok" and len(ev_vec.x_axes) >= 2 and len(ev_vec.y_axes) >= 2:
                axs, ays = [round(x) for x in ev_vec.x_axes], [round(y) for y in ev_vec.y_axes]
                vh, vv = vector_prob_grid(ev_vec.segments, axs, ays)
                hs, vs = score_grid_edges(
                    [float(x) for x in axs],
                    [float(y) for y in ays],
                    vec_h_probs=vh,
                    vec_v_probs=vv,
                    vec_observed=True,
                    tokens=tokens,
                    weights=self.fusion_weights,
                )
                tiling = solve_rectangular_tiling(hs, vs, gamma_cont=self.fusion_weights.gamma_cont)
                if passes_table_quality_gate(
                    tiling.rectangles, axs, ays, tokens, v_probs=vv, policy=self.filter_pipeline.quality_policy
                ):
                    cells = [
                        dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[axs[c0], ays[r0], axs[c1], ays[r1]])
                        for r0, r1, c0, c1 in tiling.rectangles
                    ]
                    return [
                        (
                            axs,
                            ays,
                            cells,
                            dict(
                                vertical=vv,
                                horizontal=vh,
                                recovered=[],
                                solver=f"vec_{tiling.backend}",
                                degraded_grid=tiling.degraded_grid,
                                branch_b=ev_full.branch_b_summary,
                            ),
                        )
                    ]
            from adapters.ocr.detection.horizontal_ruled import detect_horizontal_ruled_table

            hr_tables = detect_horizontal_ruled_table(
                ev_full,
                tokens,
                image.width,
                image.height,
                quality_policy=self.filter_pipeline.quality_policy,
                fusion_weights=self.fusion_weights,
            )
            if hr_tables:
                return hr_tables
            b_xs, b_ys, b_cells, b_diag = detect_borderless_band(
                tokens,
                (0.0, 0.0, float(image.width), float(image.height)),
                quality_policy=self.filter_pipeline.quality_policy,
            )
            return [(b_xs, b_ys, b_cells, b_diag)] if b_cells else []

        h_s, v_s = score_grid_edges(
            [float(x) for x in xs],
            [float(y) for y in ys],
            cv_h_probs=ev_full.h_probs,
            cv_v_probs=ev_full.v_probs,
            tokens=tokens,
            weights=self.fusion_weights,
        )
        tiling = solve_rectangular_tiling(h_s, v_s, gamma_cont=self.fusion_weights.gamma_cont)
        if not passes_table_quality_gate(
            tiling.rectangles, xs, ys, tokens, v_probs=ev_full.v_probs, policy=self.filter_pipeline.quality_policy
        ):
            return []
        cells = [
            dict(rows=[r0, r1], columns=[c0, c1], readings={}, box=[xs[c0], ys[r0], xs[c1], ys[r1]])
            for r0, r1, c0, c1 in tiling.rectangles
        ]
        return [
            (
                xs,
                ys,
                cells,
                dict(
                    vertical=ev_full.v_probs,
                    horizontal=ev_full.h_probs,
                    recovered=[],
                    solver=tiling.backend,
                    degraded_grid=tiling.degraded_grid,
                    branch_b=ev_full.branch_b_summary,
                ),
            )
        ]

    def recognize(self, **kwargs: Any) -> tuple[dict[str, Any], list[EvidenceBundle]]:
        """Delegate full `tsr-grid/1` recognition with Channel C and `verify_tsr_grid`."""
        kwargs.setdefault("channel_registry", self.channel_registry)
        return recognize_table_grid(**kwargs)


TableRecognitionPipeline = TableDetectionOrchestrator

__all__ = [
    "MAX_NESTED_DEPTH",
    "BorderlessWhitespaceDetector",
    "ChannelDetectionInput",
    "ChannelDetector",
    "ChannelDetectorRegistry",
    "ChannelEvidence",
    "CvMorphLineDetector",
    "NeuralTsrDetector",
    "TableDetectionOrchestrator",
    "TableRecognitionPipeline",
    "VectorChannelDetector",
    "default_channel_registry",
    "detect_borderless_band",
    "recognize_page_tables",
    "recognize_table_grid",
]
