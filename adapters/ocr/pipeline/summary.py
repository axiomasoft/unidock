"""Compact PageStructuralSummary (2-4 KB/page) for O(N) multipage stitching and early cutoff."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
from typing import Any

from PIL import Image

_MINHASH_PRIME = (1 << 61) - 1
_MINHASH_COEFFS: tuple[tuple[int, int], ...] = tuple(
    (((i * 2654435761 + 104729) % (_MINHASH_PRIME - 1)) + 1, (i * 2246822519 + 3266489917) % _MINHASH_PRIME)
    for i in range(64)
)
_DASH_CHARS = frozenset("-–—−")


def parse_exact_decimal(text: str) -> Decimal | None:
    """Strict non-regex, non-float Decimal parser for table numbers."""
    if not isinstance(text, str):
        return None
    raw = text.strip().replace("\u00a0", " ").replace("\u202f", " ").replace("−", "-")
    if not raw or len(raw) > 80:
        return None
    cleaned = raw.replace(" ", "")
    negative = False
    if cleaned[0] in ("+", "-"):
        negative = cleaned[0] == "-"
        cleaned = cleaned[1:]
    if not cleaned or not all(ch.isdigit() or ch in (",", ".") for ch in cleaned):
        return None
    n_comma, n_dot = cleaned.count(","), cleaned.count(".")
    if n_comma > 1 or n_dot > 1:
        return None
    if n_comma == 1 and n_dot == 1:
        cleaned = cleaned.replace(".", "").replace(",", ".") if cleaned.rfind(",") > cleaned.rfind(".") else cleaned.replace(",", "")
    elif n_comma == 1:
        cleaned = cleaned.replace(",", ".")
    if cleaned.startswith(".") or cleaned.endswith("."):
        return None
    if n_dot == 1 and n_comma == 0 and "." in raw:
        left, right = cleaned.split(".")
        if len(right) == 3 and (left == "0" or len(left) == 1):
            return None
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None
    return -val if negative and val != 0 else val


def canonical_decimal_str(val: Decimal) -> str:
    """Normalize Decimal to canonical string without trailing fractional zeros."""
    if val == 0:
        return "0"
    s = format(val.normalize(), "f")
    return (s.rstrip("0").rstrip(".") or "0") if "." in s else s


def _token_shingles(tokens: Sequence[str]) -> list[str]:
    cleaned = [t.strip().casefold() for t in tokens if t and t.strip()]
    if len(cleaned) <= 1:
        return cleaned
    return [f"{cleaned[i]} {cleaned[i + 1]}" for i in range(len(cleaned) - 1)]


def compute_minhash(tokens: Sequence[str], *, num_perm: int = 64) -> tuple[int, ...]:
    """Compute MinHash signature via datasketch when available, else deterministic universal hashing."""
    shingles = _token_shingles(tokens)
    if not shingles:
        return ()
    try:
        from datasketch import MinHash  # type: ignore[import-not-found]

        mh = MinHash(num_perm=num_perm)
        for sh in shingles:
            mh.update(sh.encode("utf-8"))
        return tuple(int(v) for v in mh.hashvalues)
    except Exception:
        pass
    coeffs = _MINHASH_COEFFS[:num_perm] if num_perm <= len(_MINHASH_COEFFS) else tuple(
        (((i * 2654435761 + 104729) % (_MINHASH_PRIME - 1)) + 1, (i * 2246822519 + 3266489917) % _MINHASH_PRIME)
        for i in range(num_perm)
    )
    hashed = [int.from_bytes(hashlib.blake2b(sh.encode("utf-8"), digest_size=8).digest(), "big") for sh in set(shingles)]
    return tuple(min((a * h + b) % _MINHASH_PRIME for h in hashed) & 0xFFFFFFFF for a, b in coeffs)


def minhash_jaccard(sig_a: Sequence[int], sig_b: Sequence[int]) -> float:
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 0.0
    return sum(1 for a, b in zip(sig_a, sig_b) if a == b) / len(sig_a)


def _dct_1d(vec: Sequence[float]) -> list[float]:
    n, factor = len(vec), math.pi / len(vec)
    return [sum(v * math.cos((i + 0.5) * k * factor) for i, v in enumerate(vec)) for k in range(n)]


def compute_phash(image: Image.Image) -> str:
    """Compute 64-bit perceptual DCT hash as 16 lowercase hex characters."""
    try:
        import imagehash  # type: ignore[import-not-found]

        return str(imagehash.phash(image)).lower().zfill(16)
    except Exception:
        pass
    raw = image.convert("L").resize((32, 32), Image.Resampling.BOX).tobytes()
    rows = [_dct_1d([float(raw[r * 32 + c]) for c in range(32)]) for r in range(32)]
    cols = [_dct_1d([rows[r][c] for r in range(32)]) for c in range(8)]
    block = [cols[c][r] for r in range(8) for c in range(8)]
    med = sorted(block[1:])[len(block[1:]) // 2]
    bits = 0
    for idx, val in enumerate(block):
        if val > med:
            bits |= 1 << (63 - idx)
    return f"{bits:016x}"


def compute_dhash(image: Image.Image) -> str:
    """Compute 64-bit horizontal difference hash as 16 lowercase hex characters."""
    try:
        import imagehash  # type: ignore[import-not-found]

        return str(imagehash.dhash(image)).lower().zfill(16)
    except Exception:
        pass
    raw = image.convert("L").resize((9, 8), Image.Resampling.BOX).tobytes()
    bits, bit_idx = 0, 63
    for r in range(8):
        off = r * 9
        for c in range(8):
            if raw[off + c] > raw[off + c + 1]:
                bits |= 1 << bit_idx
            bit_idx -= 1
    return f"{bits:016x}"


def hamming_hex(a: str, b: str) -> int:
    """Bitwise Hamming distance between two equal-length hex hash strings."""
    return (int(a, 16) ^ int(b, 16)).bit_count() if (a and b and len(a) == len(b)) else 64


def _parse_pos_int(tok: str) -> int | None:
    if not tok or not tok.isascii() or not tok.isdigit():
        return None
    val = int(tok)
    return val if val >= 1 else None


def extract_page_number_label(lines: Sequence[str]) -> tuple[int, int | None] | None:
    """Pure FSM parser for printed margin page numbers (`p/N`, `p of N`, `page p`, `- p -`, `p`)."""
    for raw in lines:
        s = raw.strip()
        if not s or len(s) > 64:
            continue
        cleaned = s.strip("()[]").strip()
        if len(cleaned) >= 3 and cleaned[0] in _DASH_CHARS and cleaned[-1] in _DASH_CHARS:
            p = _parse_pos_int(cleaned[1:-1].strip())
            if p is not None:
                return (p, None)
        if "/" in cleaned:
            parts = [part.strip() for part in cleaned.split("/")]
            if len(parts) == 2:
                p, total = _parse_pos_int(parts[0]), _parse_pos_int(parts[1])
                if p is not None and total is not None and p <= total:
                    return (p, total)
        toks = cleaned.casefold().split()
        if len(toks) == 3 and toks[1] in ("of", "из", "from"):
            p, total = _parse_pos_int(toks[0]), _parse_pos_int(toks[2])
            if p is not None and total is not None and p <= total:
                return (p, total)
        if len(toks) >= 2 and toks[0].rstrip(".") in ("page", "p", "pg", "стр", "лист", "sheet"):
            p = _parse_pos_int(toks[1].strip(",."))
            if p is not None:
                if len(toks) >= 4 and toks[2] in ("of", "из", "/"):
                    total = _parse_pos_int(toks[3].strip(",."))
                    if total is not None and p <= total:
                        return (p, total)
                return (p, None)
        if len(toks) == 1:
            p = _parse_pos_int(toks[0])
            if p is not None and p <= 10000:
                return (p, None)
    return None


def _extract_code_tokens(tokens: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    for tok in tokens:
        t = tok.strip()
        if 4 <= len(t) <= 32 and any(c.isdigit() for c in t) and any(c.isalpha() or c in "-_." for c in t):
            if parse_exact_decimal(t) is None:
                seen.add(t.upper())
                if len(seen) >= 32:
                    break
    return tuple(sorted(seen))


@dataclass(frozen=True)
class PageStructuralSummary:
    """Compact structural summary of a page (target 2-4 KB/page serialized)."""

    page_no: int
    part: str
    anchor_ref: str
    orientation: str
    width_pt: float
    height_pt: float
    raster_sha256: str
    phash: str
    dhash: str
    minhash_sig: tuple[int, ...]
    decimal_multiset: tuple[tuple[str, int], ...]
    code_tokens: tuple[str, ...]
    declared_total: str | None
    top_lines: tuple[str, ...]
    bottom_lines: tuple[str, ...]
    x_axes_norm: tuple[float, ...]
    y_axes_norm: tuple[float, ...]
    table_header_rows: tuple[tuple[str, ...], ...]
    table_col_types: tuple[str, ...]
    first_row_cells: tuple[str, ...]
    last_row_cells: tuple[str, ...]
    first_row_index: int | None
    last_row_index: int | None
    carry_forward: str | None
    brought_forward: str | None
    outline_titles: tuple[str, ...]
    body_text_excerpt: str
    has_title_block: bool
    title_text: str
    page_number_label: tuple[int, int | None] | None
    has_trailing_wrap: bool
    has_leading_wrap: bool
    schema_epoch: int
    input_fingerprint: str

    def to_graph_dict(self) -> dict[str, Any]:
        """Graph-relevant structural fields only (invariant to internal cell edits -> early cutoff)."""
        return {
            "page_no": self.page_no, "part": self.part, "anchor_ref": self.anchor_ref,
            "orientation": self.orientation, "top_lines": list(self.top_lines),
            "bottom_lines": list(self.bottom_lines),
            "x_axes_norm": [round(v, 5) for v in self.x_axes_norm],
            "y_axes_norm": [round(v, 5) for v in self.y_axes_norm],
            "table_header_rows": [list(r) for r in self.table_header_rows],
            "table_col_types": list(self.table_col_types),
            "first_row_index": self.first_row_index, "last_row_index": self.last_row_index,
            "carry_forward": self.carry_forward, "brought_forward": self.brought_forward,
            "outline_titles": list(self.outline_titles), "has_title_block": self.has_title_block,
            "title_text": self.title_text,
            "page_number_label": list(self.page_number_label) if self.page_number_label else None,
            "has_trailing_wrap": self.has_trailing_wrap, "has_leading_wrap": self.has_leading_wrap,
            "schema_epoch": self.schema_epoch,
        }

    def to_graph_summary_bytes(self) -> bytes:
        return json.dumps(self.to_graph_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def summary_sha256(self) -> str:
        return hashlib.sha256(self.to_graph_summary_bytes()).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.to_graph_dict(),
            "width_pt": round(self.width_pt, 2), "height_pt": round(self.height_pt, 2),
            "raster_sha256": self.raster_sha256, "phash": self.phash, "dhash": self.dhash,
            "minhash_sig": list(self.minhash_sig),
            "decimal_multiset": [[k, v] for k, v in self.decimal_multiset],
            "code_tokens": list(self.code_tokens), "declared_total": self.declared_total,
            "first_row_cells": list(self.first_row_cells), "last_row_cells": list(self.last_row_cells),
            "body_text_excerpt": self.body_text_excerpt, "input_fingerprint": self.input_fingerprint,
        }

    def serialized_bytes(self) -> bytes:
        return json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _normalize_axes(axes: Sequence[float]) -> tuple[float, ...]:
    vals = [float(v) for v in axes]
    if len(vals) < 2 or vals[-1] <= vals[0]:
        return ()
    if vals[0] >= -0.05 and vals[-1] <= 1.05:
        return tuple(round(v, 5) for v in vals)
    span = vals[-1] - vals[0]
    return tuple(round((v - vals[0]) / span, 5) for v in vals)


def _infer_col_types(rows: Sequence[Sequence[str]]) -> tuple[str, ...]:
    if not rows:
        return ()
    out: list[str] = []
    for c in range(max(len(r) for r in rows)):
        counts: Counter[str] = Counter()
        for r in rows:
            txt = r[c].strip() if c < len(r) else ""
            if txt:
                dec = parse_exact_decimal(txt)
                counts[("dec" if ("." in txt or "," in txt) else "int") if dec is not None else "txt"] += 1
        out.append(counts.most_common(1)[0][0] if counts else "empty")
    return tuple(out)


def _row_index_of(row: Sequence[str]) -> int | None:
    if not row:
        return None
    head = row[0].strip().rstrip(".")
    return _parse_pos_int(head) if len(head) <= 6 else None


def _opt_canonical_dec(raw: Any) -> str | None:
    if raw is None:
        return None
    d = parse_exact_decimal(str(raw))
    return canonical_decimal_str(d) if d is not None else None


def build_page_summary(
    page: Mapping[str, Any],
    *,
    page_no: int | None = None,
    part: str | None = None,
    anchor_ref: str | None = None,
    schema_epoch: int = 0,
) -> PageStructuralSummary:
    """Build a compact `PageStructuralSummary` from a neutral page dict."""
    pno = int(page_no if page_no is not None else page.get("page_no", page.get("page", 1)))
    part_id = str(part if part is not None else page.get("part", f"p{pno}"))
    anchor = str(anchor_ref if anchor_ref is not None else page.get("anchor_ref", f"{part_id}-head"))
    width_pt, height_pt = float(page.get("width_pt", 595.0)), float(page.get("height_pt", 842.0))
    orientation = str(page.get("orientation") or ("landscape" if width_pt > height_pt else "portrait"))

    text = str(page.get("text") or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    top_lines = tuple(str(x).strip()[:160] for x in (page.get("top_lines") or lines[:2]))
    bottom_lines = tuple(str(x).strip()[:160] for x in (page.get("bottom_lines") or lines[-2:]))
    rows = [tuple(str(c or "").strip() for c in r) for r in (page.get("rows") or ()) if r]
    header_rows = tuple(tuple(str(c or "").strip()[:80] for c in r) for r in (page.get("table_header_rows") or page.get("header_rows") or ()) if r)

    dec_counter: Counter[str] = Counter()
    all_tokens: list[str] = text.split()
    for r in rows:
        for c in r:
            if c:
                all_tokens.append(c)
                dec = parse_exact_decimal(c)
                if dec is not None:
                    dec_counter[canonical_decimal_str(dec)] += 1
    if not rows:
        for tok in text.split():
            dec = parse_exact_decimal(tok.strip("(),.;:"))
            if dec is not None:
                dec_counter[canonical_decimal_str(dec)] += 1
    for dval in page.get("decimals") or ():
        dec = parse_exact_decimal(str(dval))
        if dec is not None:
            dec_counter[canonical_decimal_str(dec)] += 1

    codes = tuple(sorted(set(str(c).upper() for c in (page.get("code_tokens") or ())))) or _extract_code_tokens(all_tokens)
    image = page.get("image")
    raster_sha = str(page.get("raster_sha256") or "")
    phash, dhash = str(page.get("phash") or ""), str(page.get("dhash") or "")
    if isinstance(image, Image.Image):
        raster_sha = raster_sha or hashlib.sha256(image.tobytes()).hexdigest()
        phash = phash or compute_phash(image)
        dhash = dhash or compute_dhash(image)

    declared_total = _opt_canonical_dec(page.get("declared_total"))
    if declared_total is None and page.get("declared_total") is not None:
        declared_total = str(page["declared_total"]).strip()
    cf_val, bf_val = _opt_canonical_dec(page.get("carry_forward")), _opt_canonical_dec(page.get("brought_forward"))
    first_row = tuple(c[:80] for c in rows[0]) if rows else ()
    last_row = tuple(c[:80] for c in rows[-1]) if rows else ()
    first_idx = page.get("first_row_index") if page.get("first_row_index") is not None else _row_index_of(first_row)
    last_idx = page.get("last_row_index") if page.get("last_row_index") is not None else _row_index_of(last_row)

    label_ov = page.get("page_number_label")
    if isinstance(label_ov, (tuple, list)) and len(label_ov) == 2:
        pnum_label: tuple[int, int | None] | None = (int(label_ov[0]), int(label_ov[1]) if label_ov[1] is not None else None)
    else:
        pnum_label = extract_page_number_label((*top_lines, *bottom_lines))

    minhash_sig = tuple(int(v) for v in (page.get("minhash_sig") or ())) or compute_minhash(all_tokens)
    col_types = tuple(str(t) for t in (page.get("table_col_types") or _infer_col_types(rows)))
    full_fp = hashlib.sha256(
        json.dumps(
            {
                "page_no": pno, "text": text, "rows": [list(r) for r in rows],
                "top_lines": list(top_lines), "bottom_lines": list(bottom_lines),
                "x_axes": list(page.get("x_axes") or ()), "y_axes": list(page.get("y_axes") or ()),
                "declared_total": declared_total, "carry_forward": cf_val,
                "brought_forward": bf_val, "raster_sha256": raster_sha,
            },
            sort_keys=True, ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()

    return PageStructuralSummary(
        page_no=pno, part=part_id, anchor_ref=anchor, orientation=orientation,
        width_pt=width_pt, height_pt=height_pt, raster_sha256=raster_sha,
        phash=phash, dhash=dhash, minhash_sig=minhash_sig,
        decimal_multiset=tuple(sorted(dec_counter.items())), code_tokens=codes,
        declared_total=declared_total, top_lines=top_lines, bottom_lines=bottom_lines,
        x_axes_norm=_normalize_axes(page.get("x_axes") or ()),
        y_axes_norm=_normalize_axes(page.get("y_axes") or ()),
        table_header_rows=header_rows, table_col_types=col_types,
        first_row_cells=first_row, last_row_cells=last_row,
        first_row_index=int(first_idx) if first_idx is not None else None,
        last_row_index=int(last_idx) if last_idx is not None else None,
        carry_forward=cf_val, brought_forward=bf_val,
        outline_titles=tuple(str(t).strip()[:160] for t in (page.get("outline_titles") or ()) if str(t).strip()),
        body_text_excerpt=text[:512], has_title_block=bool(page.get("has_title_block", False)),
        title_text=str(page.get("title_text") or "")[:160], page_number_label=pnum_label,
        has_trailing_wrap=bool(page.get("has_trailing_wrap", False)),
        has_leading_wrap=bool(page.get("has_leading_wrap", False)),
        schema_epoch=schema_epoch, input_fingerprint=full_fp,
    )
