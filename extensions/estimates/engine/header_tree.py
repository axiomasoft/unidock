"""Multi-tier table header tree builder with colspan/rowspan, duplicate leaf detection, and K_schema."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from adapters.extensions.schema_cache import compute_k_schema
from adapters.extensions.structural import parse_decimal_exact


@dataclass(frozen=True)
class HeaderLeaf:
    col_index: int
    leaf_text: str
    path: tuple[str, ...]
    composite_label: str
    depth: int
    is_duplicate_leaf: bool


@dataclass(frozen=True)
class HeaderTree:
    header_row_indices: tuple[int, ...]
    leaves: tuple[HeaderLeaf, ...]
    ncols: int
    k_schema: str

    def labels_by_col(self) -> dict[int, str]:
        return {leaf.col_index: leaf.composite_label for leaf in self.leaves}

    def leaf_map(self) -> dict[int, HeaderLeaf]:
        return {leaf.col_index: leaf for leaf in self.leaves}


def _row_is_data_like(row_cells: Mapping[int, str], ncols: int) -> bool:
    if ncols <= 0 or not row_cells:
        return False
    num_count = 0
    non_empty = 0
    for txt in row_cells.values():
        t = txt.strip()
        if not t:
            continue
        non_empty += 1
        if parse_decimal_exact(t) is not None:
            num_count += 1
    if non_empty == 0:
        return False
    return num_count >= max(1, (non_empty + 1) // 2) and num_count >= 2


def _fill_header_grid(
    by_row: Mapping[int, Sequence[Mapping[str, Any]]],
    sorted_rows: Sequence[int],
    ncols: int,
    max_header_rows: int,
) -> tuple[list[int], dict[tuple[int, int], str]]:
    header_rows: list[int] = []
    grid_texts: dict[tuple[int, int], str] = {}
    occupied: set[tuple[int, int]] = set()
    for r in sorted_rows:
        if len(header_rows) >= max_header_rows:
            break
        row_preview = {int(cell.get("col", 0)): str(cell.get("text", "")).strip() for cell in by_row[r]}
        if header_rows and _row_is_data_like(row_preview, ncols):
            break
        if not header_rows and _row_is_data_like(row_preview, ncols) and len(sorted_rows) == 1:
            break
        header_rows.append(r)
        for cell in by_row[r]:
            c = int(cell.get("col", 0))
            rs = max(1, int(cell.get("rowspan", 1)))
            cs = max(1, int(cell.get("colspan", 1)))
            txt = " ".join(str(cell.get("text", "")).split())
            for dr in range(rs):
                for dc in range(cs):
                    pos = (r + dr, c + dc)
                    if pos not in occupied and (c + dc) < ncols:
                        occupied.add(pos)
                        grid_texts[pos] = txt
    return header_rows, grid_texts


def _build_header_leaves(
    header_rows: Sequence[int],
    grid_texts: Mapping[tuple[int, int], str],
    ncols: int,
) -> tuple[list[HeaderLeaf], list[str]]:
    raw_paths: list[tuple[str, ...]] = []
    leaf_counts: dict[str, int] = {}
    for c in range(ncols):
        parts: list[str] = []
        for r in header_rows:
            val = grid_texts.get((r, c), "").strip()
            if val and (not parts or parts[-1].casefold() != val.casefold()):
                parts.append(val)
        leaf_txt = parts[-1] if parts else ""
        if leaf_txt:
            key = leaf_txt.casefold()
            leaf_counts[key] = leaf_counts.get(key, 0) + 1
        raw_paths.append(tuple(parts))

    leaves: list[HeaderLeaf] = []
    header_labels: list[str] = []
    for c, path in enumerate(raw_paths):
        leaf_txt = path[-1] if path else ""
        composite = " | ".join(path)
        dup = bool(leaf_txt and leaf_counts.get(leaf_txt.casefold(), 0) > 1)
        leaves.append(HeaderLeaf(c, leaf_txt, path, composite, len(path), dup))
        header_labels.append(composite)
    return leaves, header_labels


def build_header_tree(
    table: Mapping[str, Any],
    *,
    max_header_rows: int = 4,
    col_types: Sequence[str] = (),
) -> HeaderTree:
    """Expands colspan/rowspan cells into a multi-tier header tree with `K_schema`."""
    raw_cells = table.get("cells") or ()
    ncols = int(table.get("cols") or 0)
    if ncols <= 0:
        for cell in raw_cells:
            ncols = max(ncols, int(cell.get("col", 0)) + max(1, int(cell.get("colspan", 1))))
    if ncols <= 0 or not raw_cells:
        return HeaderTree((), (), 0, compute_k_schema((), ()))

    by_row: dict[int, list[Mapping[str, Any]]] = {}
    for cell in raw_cells:
        by_row.setdefault(int(cell.get("row", 0)), []).append(cell)
    header_rows, grid_texts = _fill_header_grid(by_row, sorted(by_row), ncols, max_header_rows)
    if not header_rows:
        return HeaderTree((), (), ncols, compute_k_schema((), col_types))

    leaves, header_labels = _build_header_leaves(header_rows, grid_texts, ncols)
    effective_types = tuple(col_types) if col_types else tuple("unknown" for _ in range(ncols))
    return HeaderTree(
        header_row_indices=tuple(header_rows),
        leaves=tuple(leaves),
        ncols=ncols,
        k_schema=compute_k_schema(header_labels, effective_types),
    )
