"""Fast `address/1` validator, cell address builder, and `GriTS_Top` topology similarity metric."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[3]
ADDRESS_V1_SCHEMA = Draft202012Validator(json.loads((ROOT / "schemas/v1/address.json").read_text(encoding="utf-8")))

_CELL_SEL_RE = re.compile(
    r"^(?:[A-Z]{1,2}|[A-W][A-Z]{2}|X[A-E][A-Z]|XF[A-D])"
    r"(?:[1-9][0-9]{0,5}|10[0-3][0-9]{4}|104[0-7][0-9]{3}|1048[0-4][0-9]{2}|10485[0-6][0-9]|104857[0-6])$"
)
_SHA_HEX_RE = re.compile(r"^[a-f0-9]{64}$")
_ADDR_KEYS = frozenset({"v", "space", "rev", "snap", "part", "ref", "selector"})


def _is_nonempty_str(val: Any, *, max_len: int = 160) -> bool:
    return isinstance(val, str) and 1 <= len(val) <= max_len


def _is_int_in(val: Any, lo: int, hi: int | None = None) -> bool:
    if type(val) is not int or val < lo:
        return False
    return True if hi is None else val <= hi


def is_valid_address_v1(addr: Any) -> bool:
    """Fast typed validator strictly matching `schemas/v1/address.json` (zero per-cell jsonschema overhead)."""
    if not isinstance(addr, Mapping) or set(addr.keys()) != _ADDR_KEYS:
        return False
    if addr.get("v") != 1 or type(addr.get("v")) is not int:
        return False
    if not all(_is_nonempty_str(addr.get(k)) for k in ("space", "rev", "snap", "part", "ref")):
        return False
    sel = addr.get("selector")
    if not isinstance(sel, Mapping):
        return False
    keys = set(sel.keys())
    if keys == {"cell"}:
        return isinstance(sel["cell"], str) and _CELL_SEL_RE.fullmatch(sel["cell"]) is not None
    if keys == {"kind", "path"}:
        path = sel["path"]
        return (
            _is_nonempty_str(sel["kind"])
            and isinstance(path, list)
            and 1 <= len(path) <= 128
            and all(_is_nonempty_str(p) for p in path)
        )
    if keys == {"entry"}:
        return _is_int_in(sel["entry"], 0)
    if keys == {"offset", "length"}:
        return _is_int_in(sel["offset"], 0) and _is_int_in(sel["length"], 1)
    if keys == {"page", "layer", "polygon", "transform"}:
        poly = sel["polygon"]
        return (
            _is_int_in(sel["page"], 1)
            and _is_nonempty_str(sel["layer"])
            and isinstance(sel["transform"], str)
            and _SHA_HEX_RE.fullmatch(sel["transform"]) is not None
            and isinstance(poly, list)
            and 3 <= len(poly) <= 64
            and all(
                isinstance(pt, Mapping)
                and set(pt.keys()) == {"x", "y"}
                and _is_int_in(pt["x"], -9007199254740991, 9007199254740991)
                and _is_int_in(pt["y"], -9007199254740991, 9007199254740991)
                for pt in poly
            )
        )
    return False


def _col_letters(index: int) -> str:
    n = index + 1
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def build_cell_address(
    address_base: dict[str, Any] | None,
    *,
    table_path: Sequence[str],
    row: int,
    col: int,
) -> dict[str, Any]:
    """Build schema-valid `address/1`; nested tables strictly use `nested_table_cell` + `path`."""
    base = {
        "v": 1,
        "space": str((address_base or {}).get("space", "default")),
        "rev": str((address_base or {}).get("rev", "rev0")),
        "snap": str((address_base or {}).get("snap", "snap0")),
        "part": str((address_base or {}).get("part", "ocr1")),
        "ref": str((address_base or {}).get("ref", f"{table_path[-1]}-r{row}c{col}")),
    }
    if len(table_path) > 1:
        selector: dict[str, Any] = {
            "kind": "nested_table_cell",
            "path": [str(p) for p in table_path] + [f"r{row}", f"c{col}"],
        }
    else:
        selector = {"cell": f"{_col_letters(col)}{row + 1}"}
    addr = {**base, "selector": selector}
    if not is_valid_address_v1(addr):
        ADDRESS_V1_SCHEMA.validate(addr)
    return addr


def compute_grits_top(
    pred_cells: Sequence[tuple[int, int, int, int]],
    pred_shape: tuple[int, int],
    true_cells: Sequence[tuple[int, int, int, int]],
    true_shape: tuple[int, int],
) -> float:
    """Compute factored 2D topology similarity (`GriTS_Top in [0, 1]`) over `(r0, r1, c0, c1)` cells."""
    pr, pc = pred_shape
    tr, tc = true_shape
    if pr <= 0 or pc <= 0 or tr <= 0 or tc <= 0:
        return 0.0
    p_map = {(r, c): (r1 - r0, c1 - c0) for r0, r1, c0, c1 in pred_cells for r in range(r0, r1) for c in range(c0, c1)}
    t_map = {(r, c): (r1 - r0, c1 - c0) for r0, r1, c0, c1 in true_cells for r in range(r0, r1) for c in range(c0, c1)}

    def _span_iou(a: tuple[int, int], b: tuple[int, int]) -> float:
        inter = min(a[0], b[0]) * min(a[1], b[1])
        union = a[0] * a[1] + b[0] * b[1] - inter
        return (inter / union) if union > 0 else 0.0

    if pr == tr and pc == tc:
        return sum(
            _span_iou(p_map.get((r, c), (0, 0)), t_map.get((r, c), (0, 0))) for r in range(tr) for c in range(tc)
        ) / (tr * tc)

    def _lcs_indices(a_len: int, b_len: int, sim_fn) -> list[tuple[int, int]]:
        dp = [[0.0] * (b_len + 1) for _ in range(a_len + 1)]
        for i in range(a_len):
            for j in range(b_len):
                dp[i + 1][j + 1] = max(dp[i][j] + sim_fn(i, j), dp[i][j + 1], dp[i + 1][j])
        pairs: list[tuple[int, int]] = []
        i, j = a_len, b_len
        while i > 0 and j > 0:
            if dp[i][j] == dp[i - 1][j - 1] + sim_fn(i - 1, j - 1):
                pairs.append((i - 1, j - 1))
                i -= 1
                j -= 1
            elif dp[i - 1][j] >= dp[i][j - 1]:
                i -= 1
            else:
                j -= 1
        pairs.reverse()
        return pairs

    r_pairs = _lcs_indices(
        pr,
        tr,
        lambda i, j: sum(_span_iou(p_map.get((i, c), (0, 0)), t_map.get((j, c), (0, 0))) for c in range(min(pc, tc)))
        / max(pc, tc),
    )
    c_pairs = _lcs_indices(
        pc,
        tc,
        lambda i, j: sum(_span_iou(p_map.get((r, i), (0, 0)), t_map.get((r, j), (0, 0))) for r in range(min(pr, tr)))
        / max(pr, tr),
    )
    num = sum(
        _span_iou(p_map.get((ri, ci), (0, 0)), t_map.get((rj, cj), (0, 0))) for ri, rj in r_pairs for ci, cj in c_pairs
    )
    return num / max(pr * pc, tr * tc)


__all__ = [
    "ADDRESS_V1_SCHEMA",
    "build_cell_address",
    "compute_grits_top",
    "is_valid_address_v1",
]
