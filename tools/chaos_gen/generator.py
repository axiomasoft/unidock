"""Single-Source Dual Emitter orchestrating 12-axis synthetic chaos generation."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import random
from typing import Any

from tools.chaos_gen.axes import AxisVector, latin_hypercube_sample
from tools.chaos_gen.emitters_office import (
    emit_container_zip_bytes,
    emit_docx_bytes,
    emit_ods_bytes,
    emit_xlsx_bytes,
    emit_xml_bytes,
    probe_office_backends,
)
from tools.chaos_gen.emitters_pdf import emit_pdf_bytes, probe_pdf_backends
from tools.chaos_gen.ir import (
    BlockIR,
    CellIR,
    ContentProfile,
    DocIR,
    GlobalModifier,
    PageIR,
    TableIR,
    derive_doc_key,
    emit_reference_snapshot,
)
from tools.chaos_gen.warp import (
    MAX_INVERSE_WARP_ERROR_PT,
    WarpParams,
    verify_inverse_warp_error,
    warp_params_for_severity,
    warp_rect_to_polygon_mpt,
)


@dataclass(frozen=True)
class ChaosArtifact:
    doc_key: str
    family_id: str
    artifact_ext: str
    artifact_bytes: bytes | None
    source_sha: str
    reference_snapshot: dict[str, Any]
    inverse_warp_error_pt: float
    axis_vector: dict[str, Any]
    doc_ir: DocIR


def _format_num(val: Decimal, precision_mode: str) -> str:
    txt = format(val.quantize(Decimal("0.01")), "f")
    if precision_mode == "comma_nbsp":
        whole, frac = txt.split(".")
        neg = whole.startswith("-")
        digits = whole[1:] if neg else whole
        groups: list[str] = []
        while digits:
            groups.append(digits[-3:])
            digits = digits[:-3]
        grouped = "\u00a0".join(reversed(groups))
        return f"{'-' if neg else ''}{grouped},{frac}"
    return txt


def _scale_for_mode(precision_mode: str) -> Decimal:
    if precision_mode == "scale_k1000":
        return Decimal("1000")
    if precision_mode == "scale_m001":
        return Decimal("0.001")
    return Decimal("1")


class SingleSourceChaosGenerator:
    """Produces synchronized DocIR, adversarial document artifact, and reference-snapshot/1."""

    def __init__(
        self,
        master_seed: int | str = 20261224,
        *,
        profile: ContentProfile | None = None,
    ) -> None:
        self.master_seed = master_seed
        self.profile = profile or ContentProfile()

    def build_doc_ir(
        self,
        family_idx: int,
        doc_idx: int,
        axis_vec: AxisVector,
    ) -> tuple[DocIR, WarpParams, float]:
        doc_key = derive_doc_key(self.master_seed, family_idx, doc_idx)
        seed_int = int(doc_key[:16], 16)
        rng = random.Random(seed_int)
        family_id = f"chaos_fam_{family_idx:04d}"
        snapshot_id = f"chaos_{family_idx:04d}_{doc_idx:02d}"

        width_pt, height_pt = 595.0, 842.0
        warp_params = warp_params_for_severity(
            axis_vec.geometric_warp_severity,
            seed_int,
            width_pt=width_pt,
            height_pt=height_pt,
        )
        warp_check = verify_inverse_warp_error(warp_params)
        max_warp_err = float(warp_check["max_error_pt"])

        scale_factor = _scale_for_mode(axis_vec.numeric_scale_precision)
        global_mods: list[GlobalModifier] = []
        if scale_factor != Decimal("1"):
            global_mods.append(
                GlobalModifier(
                    kind="scale_multiplier",
                    factor=scale_factor,
                    scope="document",
                    footnote_ref="fn_scale_1",
                    text=self.profile.footnote_scale_tpl.format(factor=format(scale_factor, "f")),
                    block_id="p1_fn_scale",
                )
            )

        n_pages = max(1, int(axis_vec.page_count_tier))
        pages: list[PageIR] = []
        for pno in range(1, n_pages + 1):
            blocks: list[BlockIR] = []
            edges: list[tuple[str, str]] = []

            hdr_bbox, hdr_poly = warp_rect_to_polygon_mpt((40000, 30000, 555000, 62000), warp_params)
            blocks.append(
                BlockIR(
                    block_id=f"p{pno}_hdr",
                    role="header",
                    bbox_mpt=hdr_bbox,
                    polygon_mpt=hdr_poly,
                    text=f"{self.profile.doc_title} {pno}/{n_pages}",
                    criticality="normal",
                    address_ref=f"address/1:{doc_key[:12]}:p{pno}:hdr",
                )
            )

            # Build full table/sidebar/stamp detail on page 1 (and compact rows on bulk pages).
            if pno == 1 or n_pages <= 8:
                tbl_bbox, tbl_poly = warp_rect_to_polygon_mpt((40000, 95000, 555000, 320000), warp_params)
                cells: list[CellIR] = []
                for c_idx, hname in enumerate(self.profile.headers):
                    c_span = 1
                    cells.append(
                        CellIR(
                            row=0,
                            col=c_idx,
                            colspan=c_span,
                            text=hname,
                            critical=False,
                            address_ref=f"address/1:{doc_key[:12]}:p{pno}:t0:r0c{c_idx}",
                        )
                    )
                n_data_rows = 4 if axis_vec.tetrad_density != "none" else 3
                numeric_checks: list[dict[str, Any]] = []
                tetrad_cycle = ("zero", "empty", "absent", "gap")
                total_sum = Decimal("0")
                for r_idx in range(1, n_data_rows + 1):
                    qty = Decimal(str(rng.randint(2, 12)))
                    rate = Decimal(f"{rng.randint(15, 250)}.{rng.randint(0, 99):02d}")
                    if axis_vec.numeric_scale_precision == "negative_signed" and r_idx == 2:
                        rate = -rate
                    unit = self.profile.units[(r_idx + seed_int) % len(self.profile.units)]
                    expected_tot = (qty * rate).quantize(Decimal("0.01"))
                    is_auth_err = (
                        (axis_vec.author_error_rate == "single_product_error" and r_idx == 1)
                        or (axis_vec.author_error_rate == "multi_row_error" and r_idx in (1, 2))
                    )
                    shown_tot = expected_tot + Decimal("1.00") if is_auth_err else expected_tot
                    total_sum += shown_tot

                    # Inject strict 4-state tetrad on designated row when active.
                    state = "present"
                    cell_text = _format_num(shown_tot, axis_vec.numeric_scale_precision)
                    val_dec: Decimal | None = shown_tot
                    if axis_vec.tetrad_density == "dense_all_four":
                        state = tetrad_cycle[(r_idx - 1) % 4]
                    elif axis_vec.tetrad_density == "sparse" and r_idx == n_data_rows:
                        state = tetrad_cycle[seed_int % 4]
                    if state == "zero":
                        val_dec = Decimal("0")
                        cell_text = "0"
                    elif state == "empty":
                        val_dec = None
                        cell_text = ""
                    elif state in ("absent", "gap"):
                        val_dec = None
                        cell_text = ""

                    cells.append(
                        CellIR(
                            row=r_idx,
                            col=0,
                            text=f"{self.profile.item_prefix}-{pno}-{r_idx}",
                            critical=False,
                            address_ref=f"address/1:{doc_key[:12]}:p{pno}:t0:r{r_idx}c0",
                        )
                    )
                    cells.append(
                        CellIR(
                            row=r_idx,
                            col=1,
                            text=_format_num(qty, "plain"),
                            critical=True,
                            value_decimal=qty,
                            scale_factor=scale_factor,
                            address_ref=f"address/1:{doc_key[:12]}:p{pno}:t0:r{r_idx}c1",
                        )
                    )
                    cells.append(
                        CellIR(
                            row=r_idx,
                            col=2,
                            text=unit,
                            critical=False,
                            address_ref=f"address/1:{doc_key[:12]}:p{pno}:t0:r{r_idx}c2",
                        )
                    )
                    cells.append(
                        CellIR(
                            row=r_idx,
                            col=3,
                            text=_format_num(rate, axis_vec.numeric_scale_precision),
                            critical=True,
                            value_decimal=rate,
                            scale_factor=scale_factor,
                            address_ref=f"address/1:{doc_key[:12]}:p{pno}:t0:r{r_idx}c3",
                        )
                    )
                    cells.append(
                        CellIR(
                            row=r_idx,
                            col=4,
                            text=cell_text,
                            critical=True,
                            value_decimal=val_dec,
                            value_state=state,
                            scale_factor=scale_factor,
                            author_error_in_source=is_auth_err,
                            author_expected_value=expected_tot if is_auth_err else None,
                            address_ref=f"address/1:{doc_key[:12]}:p{pno}:t0:r{r_idx}c4",
                        )
                    )
                    if state == "present":
                        numeric_checks.append(
                            {
                                "kind": "product",
                                "a": format(qty, "f"),
                                "b": format(rate, "f"),
                                "total": format(shown_tot, "f"),
                                "author_error_in_source": is_auth_err,
                            }
                        )
                blocks.append(
                    BlockIR(
                        block_id=f"p{pno}_tbl",
                        role="table",
                        bbox_mpt=tbl_bbox,
                        polygon_mpt=tbl_poly,
                        text=_format_num(total_sum, axis_vec.numeric_scale_precision),
                        criticality="critical",
                        scale_factor=scale_factor,
                        table=TableIR(rows=n_data_rows + 1, cols=5, cells=tuple(cells)),
                        numeric_checks=tuple(numeric_checks),
                        address_ref=f"address/1:{doc_key[:12]}:p{pno}:t0",
                    )
                )
                edges.append((f"p{pno}_hdr", f"p{pno}_tbl"))

                if axis_vec.layout_topology in ("sidebar_stamp", "two_column"):
                    sb_bbox, sb_poly = warp_rect_to_polygon_mpt((5000, 140000, 34000, 320000), warp_params)
                    blocks.append(
                        BlockIR(
                            block_id=f"p{pno}_sidebar",
                            role="sidebar",
                            bbox_mpt=sb_bbox,
                            polygon_mpt=sb_poly,
                            text=self.profile.sidebar_label,
                            visibility="ocg_off" if axis_vec.pdf_adversarial_traps in ("ocg_ocmd", "all_traps") else "visible",
                            criticality="context",
                            address_ref=f"address/1:{doc_key[:12]}:p{pno}:sidebar",
                        )
                    )
                if axis_vec.layout_topology == "sidebar_stamp":
                    st_bbox, st_poly = warp_rect_to_polygon_mpt((400000, 620000, 540000, 740000), warp_params)
                    blocks.append(
                        BlockIR(
                            block_id=f"p{pno}_stamp",
                            role="stamp",
                            bbox_mpt=st_bbox,
                            polygon_mpt=st_poly,
                            text=self.profile.stamp_label,
                            criticality="context",
                            address_ref=f"address/1:{doc_key[:12]}:p{pno}:stamp",
                        )
                    )
                if pno == 1 and global_mods:
                    fn_bbox, fn_poly = warp_rect_to_polygon_mpt((40000, 760000, 420000, 790000), warp_params)
                    blocks.append(
                        BlockIR(
                            block_id="p1_fn_scale",
                            role="footnote",
                            bbox_mpt=fn_bbox,
                            polygon_mpt=fn_poly,
                            text=global_mods[0].text,
                            criticality="critical",
                            scale_factor=scale_factor,
                            address_ref=f"address/1:{doc_key[:12]}:p1:fn_scale",
                        )
                    )
                    edges.append((f"p{pno}_tbl", "p1_fn_scale"))

            pages.append(
                PageIR(
                    page=pno,
                    width_mpt=width_pt * 1000.0,
                    height_mpt=height_pt * 1000.0,
                    blocks=tuple(blocks),
                    strict_order_edges=tuple(edges),
                    global_modifiers=tuple(global_mods) if pno == 1 else (),
                )
            )

        doc_ir = DocIR(
            snapshot_id=snapshot_id,
            doc_key=doc_key,
            family_id=family_id,
            pages=tuple(pages),
            global_modifiers=tuple(global_mods),
            axis_summary=axis_vec.to_dict(),
        )
        return doc_ir, warp_params, max_warp_err

    def emit_dual(
        self,
        family_idx: int,
        doc_idx: int,
        axis_vec: AxisVector,
        *,
        render_artifact: bool = True,
    ) -> ChaosArtifact:
        doc_ir, warp_params, max_warp_err = self.build_doc_ir(family_idx, doc_idx, axis_vec)
        seed_int = int(doc_ir.doc_key[:16], 16)
        fmt = axis_vec.format_family
        ext_map = {
            "pdf_vector": "pdf",
            "pdf_scan": "pdf",
            "pdf_mixed": "pdf",
            "xlsx": "xlsx",
            "ods": "ods",
            "docx": "docx",
            "xml_structured": "xml",
            "container_zip": "zip",
        }
        ext = ext_map[fmt]
        artifact_bytes: bytes | None = None
        if render_artifact:
            if fmt.startswith("pdf_"):
                artifact_bytes = emit_pdf_bytes(doc_ir, axis_vec, warp_params, seed_int)
            elif fmt == "xlsx":
                artifact_bytes = emit_xlsx_bytes(doc_ir, axis_vec)
            elif fmt == "ods":
                artifact_bytes = emit_ods_bytes(doc_ir, axis_vec)
            elif fmt == "docx":
                artifact_bytes = emit_docx_bytes(doc_ir, axis_vec)
            elif fmt == "xml_structured":
                artifact_bytes = emit_xml_bytes(doc_ir)
            else:
                artifact_bytes = emit_container_zip_bytes(doc_ir, axis_vec)
            source_sha = hashlib.sha256(artifact_bytes).hexdigest()
        else:
            source_sha = hashlib.sha256(doc_ir.doc_key.encode("ascii")).hexdigest()

        snapshot = emit_reference_snapshot(doc_ir, source_sha=source_sha)
        return ChaosArtifact(
            doc_key=doc_ir.doc_key,
            family_id=doc_ir.family_id,
            artifact_ext=ext,
            artifact_bytes=artifact_bytes,
            source_sha=source_sha,
            reference_snapshot=snapshot,
            inverse_warp_error_pt=max_warp_err,
            axis_vector=axis_vec.to_dict(),
            doc_ir=doc_ir,
        )

    def generate_batch(
        self,
        count: int = 200,
        *,
        profile: str = "ci_daily",
        out_dir: Path | None = None,
        render_artifacts_limit: int = 16,
    ) -> dict[str, Any]:
        seed_int = (
            int(self.master_seed)
            if isinstance(self.master_seed, int)
            else int(hashlib.sha256(str(self.master_seed).encode("utf-8")).hexdigest()[:8], 16)
        )
        vectors = latin_hypercube_sample(count, seed_int, profile=profile)
        max_err = 0.0
        formats_seen: set[str] = set()
        rendered_formats: set[str] = set()
        rendered_count = 0

        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)

        for idx, vec in enumerate(vectors):
            should_render = (
                vec.format_family not in rendered_formats
                or rendered_count < render_artifacts_limit
            )
            art = self.emit_dual(idx, 0, vec, render_artifact=should_render)
            formats_seen.add(vec.format_family)
            if should_render:
                rendered_formats.add(vec.format_family)
                rendered_count += 1
            if art.inverse_warp_error_pt > max_err:
                max_err = art.inverse_warp_error_pt
            if out_dir is not None and art.artifact_bytes is not None:
                (out_dir / f"{art.family_id}.{art.artifact_ext}").write_bytes(art.artifact_bytes)
                (out_dir / f"{art.family_id}.snapshot.json").write_text(
                    json.dumps(art.reference_snapshot, ensure_ascii=False, sort_keys=True) + "\n",
                    encoding="utf-8",
                )

        return {
            "schema": "chaos-gen-batch/1",
            "profile": profile,
            "families": count,
            "formats_covered": sorted(formats_seen),
            "rendered_artifacts": rendered_count,
            "max_inverse_warp_error_pt": max_err,
            "inverse_warp_limit_pt": MAX_INVERSE_WARP_ERROR_PT,
            "ok": max_err < MAX_INVERSE_WARP_ERROR_PT and len(formats_seen) == 8,
            "backends": {
                "pdf": probe_pdf_backends(),
                "office": probe_office_backends(),
            },
        }
