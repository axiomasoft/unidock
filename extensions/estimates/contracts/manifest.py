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


def infer_missing_positions(positions: set[int], row_count: int) -> list[str] | None:
    """Infer a dense sequence only if the inferred gaps fit within the observed inventory.

    Sparse identifiers and misaligned price columns give no evidence of a dense sequence.
    Never allocate a range based solely on a cell value.
    """
    if not positions:
        return []
    last = max(positions)
    if last - len(positions) > row_count:
        return None
    if len(positions) == 1:
        return []
    return [str(n) for n in range(1, last + 1) if n not in positions]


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
    def from_dict(cls, data: Mapping[str, Any]) -> ManifestWindow:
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
        return tuple(w for w in self.windows if w.required and w.missing_positions)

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
    def from_dict(cls, data: Mapping[str, Any]) -> PositionManifest:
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
    win_size = min(40, max(1, int(window_size)))
    windows: list[ManifestWindow] = []
    # Missing positions consume slots too. Anchor them to the adjacent source rows,
    # including a gap that falls exactly between two windows.
    pending = iter(sorted(missing, key=int))
    gap = next(pending, None)
    slots: list[tuple[str, bool, int, int, int | None]] = []
    previous = None
    for index, item in enumerate(items):
        row = int(item.get("row_index", index))
        page = item.get("page")
        page = page if isinstance(page, int) else None
        raw = item.get("source_position_number")
        pos = _parse_int_pos(raw)
        while gap is not None and pos is not None and int(gap) <= pos:
            slots.append((gap, True, previous if previous is not None else row, row, page))
            gap = next(pending, None)
        slots.append((str(raw or row), False, row, row, page))
        previous = row
    while gap is not None:
        slots.append((gap, True, previous or 0, previous or 0, None))
        gap = next(pending, None)

    for start in range(0, len(slots), win_size):
        chunk = slots[start : start + win_size]
        win_missing = tuple(s[0] for s in chunk if s[1])
        windows.append(
            ManifestWindow(
                window_id=f"win_{len(windows) + 1}",
                start_row=chunk[0][2],
                end_row=chunk[-1][3],
                pages=tuple(sorted({s[4] for s in chunk if s[4] is not None})),
                expected_positions=tuple(s[0] for s in chunk),
                missing_positions=win_missing,
                required=mandatory and bool(win_missing),
            )
        )
    return windows


def build_position_manifest(
    estimate: Mapping[str, Any],
    *,
    window_size: int = 40,
    source_kind: str | None = None,
) -> PositionManifest:
    """Build a typed `PositionManifest` strictly distinguishing exact, estimated, and unknown."""
    items = [it for it in (estimate.get("items") or ()) if isinstance(it, Mapping)]
    gaps_raw = [g for g in (estimate.get("gaps") or ()) if isinstance(g, Mapping)]
    gap_reasons = tuple(str(g.get("reason") or "gap") for g in gaps_raw)
    raw_passport = estimate.get("passport")
    passport = raw_passport if isinstance(raw_passport, Mapping) else {}
    src_kind = source_kind or str(passport.get("source_format") or "table_extracted")
    rows_expected = estimate.get("rows_expected")
    has_blocking_gap = any(r in _GAP_REASONS_UNKNOWN for r in gap_reasons)

    pos_numbers = tuple(
        str(it["source_position_number"]).strip()
        for it in items
        if it.get("source_position_number") is not None and str(it["source_position_number"]).strip()
    )
    int_positions = {p for p in (_parse_int_pos(p) for p in pos_numbers) if p is not None}
    missing_list = infer_missing_positions(int_positions, len(items))
    if missing_list is None:
        gap_reasons += ("position_sequence_unverified",)
        missing_list = []
        mode = "unknown"
        expected_count: int | None = None
    elif (has_blocking_gap and rows_expected is None and src_kind not in _EXACT_SOURCE_FORMATS) or (
        not items and rows_expected is None
    ):
        mode = "unknown"
        expected_count = None
    elif src_kind in _EXACT_SOURCE_FORMATS or (isinstance(rows_expected, int) and not has_blocking_gap):
        mode = "exact"
        expected_count = rows_expected if isinstance(rows_expected, int) else (len(items) + len(missing_list))
    elif len(int_positions) == len(items) and items and not has_blocking_gap:
        mode = "exact"
        expected_count = len(items) + len(missing_list)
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
