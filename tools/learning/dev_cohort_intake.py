"""D15-isolated hard-case taxonomy, dev-cohort intake validator, and staging manifest helpers."""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tools.eval.snapshots import load_archive, reserved_families
from tools.learning.gold_dataset import evaluate_gold_training_readiness
from tools.learning.io_utils import atomic_write_json as _atomic_write_json
from tools.learning.io_utils import sha256_file as _file_sha256

ROOT = Path(__file__).resolve().parents[2]
INTAKE_MANIFEST = "intake-manifest.json"
SUPPORTED_EXTENSIONS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff"})

# Strictly domain-neutral hard-case taxonomy targeting recurring OCR/TSR failure modes.
HARD_CASE_TAXONOMY: dict[str, dict[str, Any]] = {
    "skew_1_5deg": {
        "title": "Strong skew (1-5 deg) and tilted continuations",
        "min_families": 3,
        "recommended_families": 4,
        "signals": ["residual skew 1-5 deg", "tilted vertical rules", "2-row continuation headers"],
    },
    "borderless_or_partial_grid": {
        "title": "Borderless or partial/short-header grids",
        "min_families": 2,
        "recommended_families": 4,
        "signals": ["whitespace-only columns", "short vertical header dividers", "double horizontal rules"],
    },
    "stamp_over_numbers": {
        "title": "Chromatic and monochrome circular stamps over digits",
        "min_families": 3,
        "recommended_families": 4,
        "signals": ["colored ink overlapping decimals/minus", "monochrome circular seal rings"],
    },
    "handwritten_signatures_and_edits": {
        "title": "Handwritten cursive signatures, notes, and corrections",
        "min_families": 2,
        "recommended_families": 4,
        "signals": ["blue cursive signatures near tables", "pen markups and strike-through edits"],
    },
    "multiline_and_multipage_tables": {
        "title": "Multi-line wrapped cells and multi-page/stacked tables",
        "min_families": 3,
        "recommended_families": 4,
        "signals": ["3+ line cells", "stacked tables separated by white gap", "cross-page continuations"],
    },
    "italic_or_mixed_script": {
        "title": "Italic fonts and mixed Cyrillic/Latin technical codes",
        "min_families": 2,
        "recommended_families": 3,
        "signals": ["mixed script alphanumeric tokens", "condensed/italic table headers"],
    },
    "superscripts_and_symbols": {
        "title": "Superscripts, diameter symbol, and fractional punctuation",
        "min_families": 2,
        "recommended_families": 4,
        "signals": ["superscript 2/3", "slashed diameter symbol", "thin commas, dots, minus, +/-, deg, x"],
    },
    "low_contrast_photo_or_fold": {
        "title": "Low contrast, paper folds, shadows, and 90/270 deg rotations",
        "min_families": 2,
        "recommended_families": 3,
        "signals": ["scan creases/folds", "uneven lighting", "rotated non-tabular covers and footers"],
    },
}


def _load_validation_sets(validation_snapshots_dir: Path) -> tuple[set[str], set[str]]:
    val_snaps = load_archive(Path(validation_snapshots_dir), recursive=True)
    fams = set(reserved_families(val_snaps))
    shas = {str(s.get("source_sha") or "").strip().lower() for s in val_snaps if s.get("source_sha")}
    return fams, shas


def _load_intake_manifest(dev_cohort_dir: Path) -> list[dict[str, Any]]:
    path = dev_cohort_dir / INTAKE_MANIFEST
    if not path.is_file():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != "dev-cohort-intake/1":
        raise ValueError(f"unsupported_intake_schema:{data.get('schema')}")
    return [dict(item) for item in (data.get("entries") or ())]


def register_dev_document(
    dev_cohort_dir: Path,
    source_path: Path,
    *,
    family_id: str,
    category: str,
    validation_snapshots_dir: Path = ROOT / "corpus/snapshots",
    notes: str = "",
) -> dict[str, Any]:
    """Validate D15 non-overlap and register a new development document in intake-manifest.json."""
    fam = str(family_id).strip()
    if not fam:
        raise ValueError("empty_family_id")
    if category not in HARD_CASE_TAXONOMY:
        raise ValueError(f"unknown_hard_case_category:{category}")
    src = Path(source_path)
    if src.is_symlink() or not src.is_file():
        raise ValueError(f"invalid_source_file:{src}")
    if src.suffix.lower() not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"unsupported_source_extension:{src.suffix}")

    reserved_fams, reserved_shas = _load_validation_sets(validation_snapshots_dir)
    if fam in reserved_fams:
        raise ValueError(f"validation_family_overlap:{fam}")
    digest = _file_sha256(src)
    if digest in reserved_shas:
        raise ValueError(f"validation_sha_overlap:{digest[:16]}")

    cohort_root = Path(dev_cohort_dir)
    entries = _load_intake_manifest(cohort_root)
    existing_by_sha = {str(e["sha256"]): e for e in entries}
    record = {
        "file": str(src.name),
        "path": str(src.resolve()),
        "sha256": digest,
        "family_id": fam,
        "category": category,
        "cohort": "development",
        "registered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "notes": notes,
    }
    existing_by_sha[digest] = record
    sorted_entries = sorted(
        existing_by_sha.values(), key=lambda e: (str(e["category"]), str(e["family_id"]), str(e["file"]))
    )
    _atomic_write_json(
        cohort_root / INTAKE_MANIFEST,
        {
            "schema": "dev-cohort-intake/1",
            "cohort": "development",
            "entries": sorted_entries,
        },
    )
    return record


def _collect_dev_cohort_artifacts(
    cohort_root: Path,
) -> tuple[list[Path], dict[str, str], list[dict[str, Any]], list[dict[str, Any]]]:
    unpacked_dir = cohort_root / "unpacked"
    snaps_dir = cohort_root / "snapshots"
    unpacked_files: list[Path] = []
    if unpacked_dir.is_dir():
        unpacked_files = sorted(
            p
            for p in unpacked_dir.rglob("*")
            if p.is_file() and not p.is_symlink() and p.suffix.lower() in SUPPORTED_EXTENSIONS
        )
    file_shas = {str(p.relative_to(unpacked_dir)): _file_sha256(p) for p in unpacked_files}
    manifest_entries = _load_intake_manifest(cohort_root)
    dev_snaps: list[dict[str, Any]] = []
    if snaps_dir.is_dir() and (snaps_dir / "SHA256SUMS").is_file():
        sums_lines = [
            ln.strip() for ln in (snaps_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines() if ln.strip()
        ]
        if sums_lines:
            dev_snaps = load_archive(snaps_dir, recursive=True)
    return unpacked_files, file_shas, manifest_entries, dev_snaps


def _build_taxonomy_buckets(manifest_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cat_families: dict[str, set[str]] = {k: set() for k in HARD_CASE_TAXONOMY}
    for e in manifest_entries:
        cat = str(e.get("category") or "")
        fam = str(e.get("family_id") or "").strip()
        if cat in cat_families and fam:
            cat_families[cat].add(fam)
    buckets: list[dict[str, Any]] = []
    for cat, spec in HARD_CASE_TAXONOMY.items():
        have = len(cat_families[cat])
        min_f, rec_f = int(spec["min_families"]), int(spec["recommended_families"])
        buckets.append(
            {
                "category": cat,
                "title": spec["title"],
                "signals": list(spec["signals"]),
                "current_families": have,
                "min_families": min_f,
                "recommended_families": rec_f,
                "missing_for_min": max(0, min_f - have),
                "missing_for_recommended": max(0, rec_f - have),
            }
        )
    return buckets


def inspect_dev_cohort(
    dev_cohort_dir: Path,
    *,
    validation_snapshots_dir: Path = ROOT / "corpus/snapshots",
    synthetic_dir: Path | None = ROOT / "learning/cache/synthetic",
) -> dict[str, Any]:
    """Audit dev-cohort contents against the 66 validation families and emit hard-case gap report."""
    cohort_root = Path(dev_cohort_dir)
    unpacked_dir, snaps_dir = cohort_root / "unpacked", cohort_root / "snapshots"
    reserved_fams, reserved_shas = _load_validation_sets(validation_snapshots_dir)
    unpacked_files, file_shas, manifest_entries, dev_snaps = _collect_dev_cohort_artifacts(cohort_root)

    manifest_fams = {str(e["family_id"]).strip() for e in manifest_entries if e.get("family_id")}
    manifest_shas = {str(e["sha256"]).strip().lower() for e in manifest_entries if e.get("sha256")}
    snap_fams = {str(s["family_id"]).strip() for s in dev_snaps if s.get("family_id")}
    snap_shas = {str(s.get("source_sha") or "").strip().lower() for s in dev_snaps if s.get("source_sha")}
    all_dev_fams = manifest_fams | snap_fams
    all_dev_shas = set(file_shas.values()) | manifest_shas | snap_shas
    family_overlaps = sorted(all_dev_fams & reserved_fams)
    sha_overlaps = sorted(all_dev_shas & reserved_shas)
    cohort_isolation_ok = not family_overlaps and not sha_overlaps

    buckets = _build_taxonomy_buckets(manifest_entries)
    syn_arg = synthetic_dir if (synthetic_dir is not None and Path(synthetic_dir).is_dir()) else None
    readiness = evaluate_gold_training_readiness(
        validation_snapshots_dir,
        train_snapshots_dir=snaps_dir if dev_snaps else None,
        synthetic_dir=syn_arg,
    )
    critic_branch = next(b for b in readiness["branches"] if b["branch"] == "critic_v2")
    status_counts = Counter(str(s.get("status") or "silver") for s in dev_snaps)

    return {
        "schema": "dev-cohort-intake-report/1",
        "dev_cohort_dir": str(cohort_root),
        "validation_snapshots_count": readiness["validation_archive"]["total_snapshots"],
        "reserved_validation_families": len(reserved_fams),
        "unpacked_file_count": len(unpacked_files),
        "registered_entries": len(manifest_entries),
        "dev_snapshots_count": len(dev_snaps),
        "dev_snapshot_statuses": dict(status_counts),
        "unique_dev_families": len(all_dev_fams),
        "family_overlaps": family_overlaps,
        "sha_overlaps": sha_overlaps,
        "cohort_isolation_ok": cohort_isolation_ok,
        "ready_for_silver_run": cohort_isolation_ok and len(all_dev_fams) >= 15,
        "ready_for_training": bool(cohort_isolation_ok and critic_branch["ready"]),
        "readiness": readiness,
        "taxonomy": buckets,
        "totals": {
            "min_families": sum(b["min_families"] for b in buckets),
            "recommended_families": sum(b["recommended_families"] for b in buckets),
            "current_families": len(all_dev_fams),
            "min_real_rows_critic_v2": critic_branch["min_real_rows"],
            "recommended_rows_per_family": 5,
        },
        "commands": {
            "review_studio": f"python3 -B -m adapters.host.review --snapshots {snaps_dir} --unpacked {unpacked_dir} --port 8766",
            "check_gold": f"python3 -B -m tools.learning check-gold --train-snapshots {snaps_dir} --synthetic-dir learning/cache/synthetic",
            "export_bundle": f"python3 -B -m tools.learning export-dev-bundle --train-snapshots {snaps_dir} --synthetic-dir learning/cache/synthetic --out learning/datasets/critic_v2/dev-bundle",
        },
    }


def render_taxonomy_markdown(report: Mapping[str, Any]) -> str:
    """Render concise Russian markdown summary for T20 dev-cohort intake and hard-case targets."""
    totals = report.get("totals") or {}
    lines = [
        "# T20: Таксономия сложных кейсов и статус `learning/cohorts/development/`",
        "",
        f"- Изоляция D15 (`cohort_isolation_ok`): **`{report.get('cohort_isolation_ok')}`** (`family_overlaps={len(report.get('family_overlaps') or ())}`, `sha_overlaps={len(report.get('sha_overlaps') or ())}`)",
        f"- Зарезервировано валидационных семейств (`corpus/snapshots/`): `{report.get('reserved_validation_families')}` (`{report.get('validation_snapshots_count')}` документов)",
        f"- Найдено в `dev-cohort`: файлов=`{report.get('unpacked_file_count')}`, зарегистрировано=`{report.get('registered_entries')}`, снимков=`{report.get('dev_snapshots_count')}`, уникальных семейств=`{report.get('unique_dev_families')}`",
        f"- Готово к прогону `silver`: **`{report.get('ready_for_silver_run')}`** | Готово к обучению `critic_v2`: **`{report.get('ready_for_training')}`**",
        f"- Целевой объём: минимум **`{totals.get('min_families')}`** новых семейств (порог `critic_v2`: `>= 15` семейств и `>= 150` строк); рекомендуется **`{totals.get('recommended_families')}`** семейств × `>= {totals.get('recommended_rows_per_family')}` документов/строк для `Kish DEFF n_eff >= 30`.",
        "",
        "## Необходимые категории (0 пересечения с `corpus/snapshots/`)",
        "",
        "| Категория | Описание | Признаки | Есть | Мин. | Рек. | Не хватает (мин/рек) |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for b in report.get("taxonomy") or ():
        sigs = "; ".join(b.get("signals") or ())
        lines.append(
            f"| `{b['category']}` | {b['title']} | {sigs} | {b['current_families']} | "
            f"{b['min_families']} | {b['recommended_families']} | "
            f"{b['missing_for_min']}/{b['missing_for_recommended']} |"
        )
    cmds = report.get("commands") or {}
    lines.extend(
        [
            "",
            "## Команды приёма и ручной проверки",
            "",
            "```bash",
            "# 1. Регистрация файла с fail-closed проверкой D15 (повторить для каждого файла):",
            "python3 -B -m tools.learning intake-dev-cohort --register-file learning/cohorts/development/unpacked/<FILE>.pdf --family-id <NEW_FAMILY_ID> --category <CATEGORY>",
            "",
            "# 2. Проверка непересечения и отчёт покрытия:",
            "python3 -B -m tools.learning intake-dev-cohort --out target/reports/dev-cohort-taxonomy.json --md-out target/reports/dev-cohort-taxonomy.md",
            "",
            "# 3. Ручное подтверждение silver -> gold_verified:",
            str(cmds.get("review_studio") or ""),
            "",
            "# 4. Проверка Readiness Gate и экспорт dev-bundle:",
            str(cmds.get("check_gold") or ""),
            str(cmds.get("export_bundle") or ""),
            "```",
        ]
    )
    return "\n".join(lines) + "\n"


__all__ = [
    "HARD_CASE_TAXONOMY",
    "INTAKE_MANIFEST",
    "SUPPORTED_EXTENSIONS",
    "inspect_dev_cohort",
    "register_dev_document",
    "render_taxonomy_markdown",
]
