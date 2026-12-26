"""Helpers to dump visual audit packs for independent critic review."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from benchmarks.corpus.core import ROOT


def write_visual_dump_entry(
    dump_root: Path,
    *,
    code: str,
    fmt: str,
    ref: dict[str, Any],
    actual: dict[str, Any],
    rep: Any,
    native_gaps: list[str],
    elapsed_s: float,
) -> dict[str, Any]:
    """Write `<CODE>_{local,ref,diff}.json` and return a manifest row."""
    dumps_dir = dump_root / "dumps"
    dumps_dir.mkdir(parents=True, exist_ok=True)
    loc_p = dumps_dir / f"{code}_local.json"
    ref_p = dumps_dir / f"{code}_ref.json"
    dif_p = dumps_dir / f"{code}_diff.json"
    loc_p.write_text(json.dumps(actual, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ref_p.write_text(json.dumps(ref, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    diff_doc = {
        "code": code,
        "passed": rep.passed,
        "matched": rep.matched,
        "missing_blocks": rep.missing_blocks,
        "extra_blocks": rep.extra_blocks,
        "critical_mismatches": rep.critical_mismatches,
        "topology_diffs": rep.topology_diffs,
        "diagnostics": rep.diagnostics,
        "native_gaps": native_gaps,
    }
    dif_p.write_text(json.dumps(diff_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pages_dir = ROOT / "target/reports/visual-critic/iter1/pages"
    page_imgs = [
        str(pages_dir / f"{code}_p{pg['page']}.png")
        for pg in actual.get("pages") or ()
        if (pages_dir / f"{code}_p{pg['page']}.png").is_file()
    ]
    tbls = [
        f"p{pg['page']}:{b['table']['rows']}x{b['table']['cols']}({len(b['table']['cells'])})"
        for pg in actual.get("pages") or ()
        for b in pg.get("blocks") or ()
        if b.get("role") == "table" and isinstance(b.get("table"), dict)
    ]
    return {
        "code": code,
        "format": fmt,
        "pages": page_imgs,
        "page_count": len(actual.get("pages") or ()),
        "ref_json": str(ref_p),
        "local_json": str(loc_p),
        "diff_json": str(dif_p),
        "seconds": elapsed_s,
        "passed": rep.passed,
        "matched": rep.matched,
        "missing": len(rep.missing_blocks),
        "extra": len(rep.extra_blocks),
        "crit": len(rep.critical_mismatches),
        "topo": len(rep.topology_diffs),
        "iou": rep.diagnostics.get("page_set_iou"),
        "teds": rep.diagnostics.get("teds_struct"),
        "cdm": rep.diagnostics.get("cdm"),
        "native_gaps": native_gaps,
        "tables": tbls,
    }


def write_visual_manifest(
    dump_root: Path,
    *,
    elapsed_s: float,
    passed: int,
    total: int,
    manifest_docs: list[dict[str, Any]],
) -> None:
    """Persist sorted `manifest.json` for a visual critic dump directory."""
    manifest_docs.sort(key=lambda m: m["code"])
    dump_root.mkdir(parents=True, exist_ok=True)
    (dump_root / "manifest.json").write_text(
        json.dumps(
            {
                "elapsed_s": elapsed_s,
                "out_root": str(dump_root),
                "audit_passed": f"{passed}/{total}",
                "visual_docs": manifest_docs,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
