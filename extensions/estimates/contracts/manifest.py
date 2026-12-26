"""Typed PositionManifest contract (`exact` / `estimated` / `unknown`) for window planning."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MANIFEST_MODES = frozenset({"exact", "estimated", "unknown"})
_EXACT_SOURCE_FORMATS = frozenset({"gge_xml", "gsfx", "fns_xml", "arps_1_10", "smeta_ru_structured"})
_GAP_REASONS_UNKNOWN = frozenset({"unreadable_block", "missing_page_gap", "unresolved_table_header"})


def _parse_int_pos(raw: Any) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    for prefix in ("поз.", "поз", "№"):
        if text.casefold().startswith(prefix):
            text = text[len(prefix) :].strip()
    digits: list[str] = []
    for ch in text:
        if ch.isascii() and ch.isdigit():
            digits.append(ch)
        elif digits:
            break
    if not digits:
        return None
    val = int("".join(digits))
    return val if val >= 1 else None


@dataclass(frozen=True)
class ManifestWindow:
    window_id: str
    start_row: int
    end_row: int
    pages: tuple[int, ...]
    expected_positions: tuple[str, ...]
    missing_positions: tuple[str, ...]
    required: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "start_row": self.start_row,
            "end_row": self.end_row,
            "pages": list(self.pages),
            "expected_positions": list(self.expected_positions),
            "missing_positions": list(self.missing_positions),
            "required": self.required,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ManifestWindow":
        return cls(
            window_id=str(data["window_id"]),
            start_row=int(data["start_row"]),
            end_row=int(data["end_row"]),
            pages=tuple(int(p) for p in data.get("pages") or ()),
            expected_positions=tuple(str(p) for p in data.get("expected_positions") or ()),
            missing_positions=tuple(str(p) for p in data.get("missing_positions") or ()),
            required=bool(data.get("required", False)),
        )


@dataclass(frozen=True)
class PositionManifest:
    """Preliminary position inventory distinguishing exact, estimated, and unknown coverage."""

    mode: str
    expected_count: int | None
    extracted_count: int
    position_numbers: tuple[str, ...]
    missing_positions: tuple[str, ...]
    mandatory: bool
    source_kind: str
    windows: tuple[ManifestWindow, ...] = ()
    gaps: tuple[str, ...] = ()
    address: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.mode not in MANIFEST_MODES:
            raise ValueError(f"invalid_manifest_mode:{self.mode}")
        if self.mandatory != (self.mode == "exact"):
            raise ValueError("manifest_mandatory_requires_exact_mode")

    def plan_backfill_windows(self) -> tuple[ManifestWindow, ...]:
        """Return only windows that have missing positions (for targeted backfill)."""
        return tuple(w for w in self.windows if w.missing_positions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "expected_count": self.expected_count,
            "extracted_count": self.extracted_count,
            "position_numbers": list(self.position_numbers),
            "missing_positions": list(self.missing_positions),
            "mandatory": self.mandatory,
            "source_kind": self.source_kind,
            "windows": [w.to_dict() for w in self.windows],
            "gaps": list(self.gaps),
            "address": dict(self.address) if isinstance(self.address, Mapping) else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PositionManifest":
        return cls(
            mode=str(data["mode"]),
            expected_count=int(data["expected_count"]) if data.get("expected_count") is not None else None,
            extracted_count=int(data["extracted_count"]),
            position_numbers=tuple(str(p) for p in data.get("position_numbers") or ()),
            missing_positions=tuple(str(p) for p in data.get("missing_positions") or ()),
            mandatory=bool(data["mandatory"]),
            source_kind=str(data.get("source_kind") or "unknown"),
            windows=tuple(ManifestWindow.from_dict(w) for w in data.get("windows") or ()),
            gaps=tuple(str(g) for g in data.get("gaps") or ()),
            address=dict(data["address"]) if isinstance(data.get("address"), Mapping) else None,
        )


def _chunk_windows(
    items: Sequence[Mapping[str, Any]],
    missing: Sequence[str],
    *,
    window_size: int,
    mandatory: bool,
) -> list[ManifestWindow]:
    if not items and not missing:
        return []
    win_size = max(1, int(window_size))
    windows: list[ManifestWindow] = []
    if not items:
        return [
            ManifestWindow(
                window_id="win_1",
                start_row=0,
                end_row=0,
                pages=(),
                expected_positions=tuple(missing),
                missing_positions=tuple(missing),
                required=mandatory,
            )
        ]
    missing_ints = {p for p in (_parse_int_pos(m) for m in missing) if p is not None}
    for start in range(0, len(items), win_size):
        chunk = items[start : start + win_size]
        r_start = int(chunk[0].get("row_index", start))
        r_end = int(chunk[-1].get("row_index", start + len(chunk) - 1))
        pages = tuple(sorted({int(it["page"]) for it in chunk if isinstance(it.get("page"), int)}))
        expected = tuple(
            str(it.get("source_position_number") or it.get("row_index"))
            for it in chunk
        )
        pos_ints = [p for p in (_parse_int_pos(it.get("source_position_number")) for it in chunk) if p is not None]
        lo = min(pos_ints) if pos_ints else 0
        hi = max(pos_ints) if pos_ints else -1
        win_missing = tuple(str(m) for m in sorted(missing_ints) if lo <= m <= hi) if pos_ints else ()
        windows.append(
            ManifestWindow(
                window_id=f"win_{len(windows) + 1}",
                start_row=r_start,
                end_row=r_end,
                pages=pages,
                expected_positions=expected,
                missing_positions=win_missing,
                required=mandatory and bool(win_missing),
            )
        )
    return windows


def build_position_manifest(
    estimate: Mapping[str, Any],
    *,
    window_size: int = 50,
    source_kind: str | None = None,
) -> PositionManifest:
    """Build a typed `PositionManifest` strictly distinguishing exact, estimated, and unknown."""
    items = [it for it in (estimate.get("items") or ()) if isinstance(it, Mapping)]
    gaps_raw = [g for g in (estimate.get("gaps") or ()) if isinstance(g, Mapping)]
    gap_reasons = tuple(str(g.get("reason") or "gap") for g in gaps_raw)
    passport = estimate.get("passport") if isinstance(estimate.get("passport"), Mapping) else {}
    src_kind = source_kind or str(passport.get("source_format") or "table_extracted")
    rows_expected = estimate.get("rows_expected")
    has_blocking_gap = any(r in _GAP_REASONS_UNKNOWN for r in gap_reasons)

    pos_numbers = tuple(
        str(it["source_position_number"]).strip()
        for it in items
        if it.get("source_position_number") is not None and str(it["source_position_number"]).strip()
    )
    int_positions = sorted({p for p in (_parse_int_pos(p) for p in pos_numbers) if p is not None})
    missing_list: list[str] = []
    if len(int_positions) >= 2:
        expected_seq = set(range(1, max(int_positions) + 1))
        missing_list = [str(n) for n in sorted(expected_seq - set(int_positions))]

    if has_blocking_gap and rows_expected is None and src_kind not in _EXACT_SOURCE_FORMATS:
        mode = "unknown"
        expected_count: int | None = None
    elif not items and rows_expected is None:
        mode = "unknown"
        expected_count = None
    elif src_kind in _EXACT_SOURCE_FORMATS or (isinstance(rows_expected, int) and not has_blocking_gap):
        mode = "exact"
        expected_count = rows_expected if isinstance(rows_expected, int) else (len(items) + len(missing_list))
    elif int_positions and len(pos_numbers) == len(items) and not has_blocking_gap:
        mode = "exact"
        expected_count = max(int_positions)
    else:
        mode = "estimated"
        expected_count = max(len(items), max(int_positions) if int_positions else 0) or None

    mandatory = mode == "exact"
    windows = _chunk_windows(items, missing_list, window_size=window_size, mandatory=mandatory)
    addr = estimate.get("source_address") if isinstance(estimate.get("source_address"), Mapping) else None
    return PositionManifest(
        mode=mode,
        expected_count=expected_count,
        extracted_count=len(items),
        position_numbers=pos_numbers,
        missing_positions=tuple(missing_list),
        mandatory=mandatory,
        source_kind=src_kind,
        windows=tuple(windows),
        gaps=gap_reasons,
        address=dict(addr) if addr is not None else None,
    )
