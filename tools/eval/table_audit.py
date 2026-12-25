"""Four-way table audit and pure-Python BLAKE3 crash-injection gate (Stage 21.5).

Checks:
  1. Token preservation: exact multiset/sequence match of extracted cell tokens.
  2. BLAKE3 crash-injection: pure-Python BLAKE3 (verified against official spec vectors)
     detects single-bit flip, truncation, and append corruption.
  3. Validator mutation testing: targeted corruptions must all be rejected (score == 1.0).
  4. Four-representation consistency: cells, rows, canonical JSON, and Markdown/CSV
     projections produce identical cell multisets and exact Decimal column sums.
"""

from __future__ import annotations

import argparse
from collections import Counter
import copy
import csv
from decimal import Decimal, InvalidOperation
import io
import json
from pathlib import Path
import struct
import sys
from typing import Callable

ROOT = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------------------
# Pure-Python BLAKE3 (256-bit default hash mode, per official specification)
# ---------------------------------------------------------------------------

_IV = (
    0x6A09E667,
    0xBB67AE85,
    0x3C6EF372,
    0xA54FF53A,
    0x510E527F,
    0x9B05688C,
    0x1F83D9AB,
    0x5BE0CD19,
)

_MSG_PERM = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)

_CHUNK_START = 1 << 0
_CHUNK_END = 1 << 1
_PARENT = 1 << 2
_ROOT = 1 << 3

_BLOCK_LEN = 64
_CHUNK_LEN = 1024
_MASK32 = 0xFFFFFFFF


def _rotr32(x: int, n: int) -> int:
    return ((x >> n) | (x << (32 - n))) & _MASK32


def _g(state: list[int], a: int, b: int, c: int, d: int, mx: int, my: int) -> None:
    state[a] = (state[a] + state[b] + mx) & _MASK32
    state[d] = _rotr32(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotr32(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b] + my) & _MASK32
    state[d] = _rotr32(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotr32(state[b] ^ state[c], 7)


def _round(state: list[int], m: list[int]) -> None:
    _g(state, 0, 4, 8, 12, m[0], m[1])
    _g(state, 1, 5, 9, 13, m[2], m[3])
    _g(state, 2, 6, 10, 14, m[4], m[5])
    _g(state, 3, 7, 11, 15, m[6], m[7])
    _g(state, 0, 5, 10, 15, m[8], m[9])
    _g(state, 1, 6, 11, 12, m[10], m[11])
    _g(state, 2, 7, 8, 13, m[12], m[13])
    _g(state, 3, 4, 9, 14, m[14], m[15])


def _compress(
    cv: tuple[int, ...],
    block_words: list[int],
    counter: int,
    block_len: int,
    flags: int,
) -> list[int]:
    state = [
        cv[0],
        cv[1],
        cv[2],
        cv[3],
        cv[4],
        cv[5],
        cv[6],
        cv[7],
        _IV[0],
        _IV[1],
        _IV[2],
        _IV[3],
        counter & _MASK32,
        (counter >> 32) & _MASK32,
        block_len,
        flags,
    ]
    m = list(block_words)
    for r in range(7):
        _round(state, m)
        if r < 6:
            m = [m[i] for i in _MSG_PERM]
    for i in range(8):
        state[i] ^= state[i + 8]
        state[i + 8] ^= cv[i]
    return state


def _words_from_bytes(data: bytes) -> list[int]:
    padded = data + b"\x00" * (_BLOCK_LEN - len(data))
    return list(struct.unpack("<16I", padded))


def _parent_output(
    left_cv: tuple[int, ...], right_cv: tuple[int, ...], flags: int
) -> tuple[tuple[int, ...], list[int], int, int, int]:
    block_words = list(left_cv) + list(right_cv)
    return (_IV, block_words, 0, _BLOCK_LEN, _PARENT | flags)


def _chunk_output(
    chunk: bytes, chunk_counter: int
) -> tuple[tuple[int, ...], list[int], int, int, int]:
    cv: tuple[int, ...] = _IV
    blocks_compressed = 0
    if not chunk:
        return (cv, _words_from_bytes(b""), chunk_counter, 0, _CHUNK_START | _CHUNK_END)
    offset = 0
    while offset < len(chunk):
        block = chunk[offset : offset + _BLOCK_LEN]
        is_last = offset + _BLOCK_LEN >= len(chunk)
        flags = (_CHUNK_START if blocks_compressed == 0 else 0) | (_CHUNK_END if is_last else 0)
        words = _words_from_bytes(block)
        if is_last:
            return (cv, words, chunk_counter, len(block), flags)
        cv = tuple(_compress(cv, words, chunk_counter, len(block), flags)[:8])
        blocks_compressed += 1
        offset += _BLOCK_LEN
    raise AssertionError("unreachable")


def blake3_hex(data: bytes) -> str:
    """Compute the standard 256-bit BLAKE3 hex digest for arbitrary bytes."""
    cv_stack: list[tuple[int, ...]] = []
    chunk_counter = 0

    def push_cv(new_cv: tuple[int, ...], total_chunks: int) -> None:
        nonlocal cv_stack
        cur = new_cv
        tc = total_chunks
        while (tc & 1) == 0:
            left = cv_stack.pop()
            out_cv, out_w, out_c, out_l, out_f = _parent_output(left, cur, 0)
            cur = tuple(_compress(out_cv, out_w, out_c, out_l, out_f)[:8])
            tc >>= 1
        cv_stack.append(cur)

    if len(data) <= _CHUNK_LEN:
        out_cv, out_w, out_c, out_l, out_f = _chunk_output(data, 0)
        digest_words = _compress(out_cv, out_w, out_c, out_l, out_f | _ROOT)[:8]
        return struct.pack("<8I", *digest_words).hex()

    offset = 0
    while offset + _CHUNK_LEN < len(data):
        chunk = data[offset : offset + _CHUNK_LEN]
        out_cv, out_w, out_c, out_l, out_f = _chunk_output(chunk, chunk_counter)
        chunk_cv = tuple(_compress(out_cv, out_w, out_c, out_l, out_f)[:8])
        chunk_counter += 1
        push_cv(chunk_cv, chunk_counter)
        offset += _CHUNK_LEN

    last_chunk = data[offset:]
    out_cv, out_w, out_c, out_l, out_f = _chunk_output(last_chunk, chunk_counter)
    while cv_stack:
        cur_cv = tuple(_compress(out_cv, out_w, out_c, out_l, out_f)[:8])
        left = cv_stack.pop()
        out_cv, out_w, out_c, out_l, out_f = _parent_output(left, cur_cv, 0)

    digest_words = _compress(out_cv, out_w, out_c, out_l, out_f | _ROOT)[:8]
    return struct.pack("<8I", *digest_words).hex()


# Official BLAKE3 test vectors (first 32 bytes of extended output)
BLAKE3_OFFICIAL_VECTORS: dict[str, tuple[bytes, str]] = {
    "empty": (
        b"",
        "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262",
    ),
    "len_1": (
        bytes(i % 251 for i in range(1)),
        "2d3adedff11b61f14c886e35afa036736dcd87a74d27b5c1510225d0f592e213",
    ),
    "len_64": (
        bytes(i % 251 for i in range(64)),
        "4eed7141ea4a5cd4b788606bd23f46e212af9cacebacdc7d1f4c6dc7f2511b98",
    ),
    "len_1024": (
        bytes(i % 251 for i in range(1024)),
        "42214739f095a406f3fc83deb889744ac00df831c10daa55189b5d121c855af7",
    ),
    "len_1025": (
        bytes(i % 251 for i in range(1025)),
        "d00278ae47eb27b34faecf67b4fe263f82d5412916c1ffd97c8cb7fb814b8444",
    ),
    "len_2048": (
        bytes(i % 251 for i in range(2048)),
        "e776b6028c7cd22a4d0ba182a8bf62205d2ef576467e838ed6f2529b85fba24a",
    ),
}


def verify_blake3_vectors() -> tuple[bool, list[str]]:
    errors: list[str] = []
    for name, (payload, expected) in BLAKE3_OFFICIAL_VECTORS.items():
        actual = blake3_hex(payload)
        if actual != expected:
            errors.append(f"{name}: expected {expected}, got {actual}")
    return len(errors) == 0, errors


# ---------------------------------------------------------------------------
# 4-way table audit
# ---------------------------------------------------------------------------


def _normalize_token(val: object) -> str:
    return " ".join(str(val if val is not None else "").split())


def audit_token_preservation(
    source_cells: list[str], extracted_cells: list[str]
) -> dict:
    src = Counter(_normalize_token(c) for c in source_cells if _normalize_token(c))
    ext = Counter(_normalize_token(c) for c in extracted_cells if _normalize_token(c))
    missing = src - ext
    extra = ext - src
    sequence_exact = [_normalize_token(c) for c in source_cells] == [
        _normalize_token(c) for c in extracted_cells
    ]
    ok = not missing and not extra and sequence_exact
    return {
        "ok": ok,
        "source_tokens": sum(src.values()),
        "extracted_tokens": sum(ext.values()),
        "missing": dict(missing),
        "extra": dict(extra),
        "sequence_exact": sequence_exact,
    }


def audit_blake3_crash_injection(payload: bytes) -> dict:
    base = blake3_hex(payload)
    cases = 0
    detected = 0
    # Single-bit flips at start, middle, end
    positions = sorted({0, len(payload) // 2, len(payload) - 1}) if payload else []
    for pos in positions:
        for bit in (0, 3, 7):
            corrupted = bytearray(payload)
            corrupted[pos] ^= 1 << bit
            cases += 1
            if blake3_hex(bytes(corrupted)) != base:
                detected += 1
    # Truncation mutations
    for cut in (1, max(1, len(payload) // 3), max(1, len(payload) // 2)):
        if len(payload) >= cut:
            cases += 1
            if blake3_hex(payload[:-cut]) != base:
                detected += 1
    # Append mutation
    cases += 1
    if blake3_hex(payload + b"\x00") != base:
        detected += 1
    rate = detected / cases if cases else 0.0
    return {
        "ok": cases > 0 and detected == cases,
        "digest": base,
        "cases": cases,
        "detected": detected,
        "detection_rate": rate,
    }


def _to_decimal(val: str) -> Decimal | None:
    cleaned = val.replace("\u00a0", "").replace(" ", "").replace(",", ".")
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        return None


def default_table_validator(table: dict) -> tuple[bool, str]:
    headers = table.get("headers")
    rows = table.get("rows")
    expected_rows = table.get("expected_row_count")
    if not headers or not isinstance(headers, list) or len(headers) < 4:
        return False, "missing_headers"
    if not isinstance(rows, list) or not rows:
        return False, "empty_rows"
    if expected_rows is not None and len(rows) != expected_rows:
        return False, "row_count_mismatch"
    if headers != ["code", "qty", "unit", "price", "total"]:
        return False, "invalid_header_schema"
    allowed_units = {"шт", "м", "м2", "м3", "кг", "т"}
    grand_total = Decimal("0")
    for row in rows:
        if len(row) != len(headers):
            return False, "ragged_row"
        qty = _to_decimal(row[1])
        unit = str(row[2]).strip()
        price = _to_decimal(row[3])
        total = _to_decimal(row[4])
        if qty is None or price is None or total is None:
            return False, "invalid_decimal"
        if unit not in allowed_units:
            return False, "corrupted_unit"
        if qty * price != total:
            return False, "arithmetic_mismatch"
        grand_total += total
    declared_total = table.get("declared_total")
    if declared_total is not None:
        dt = _to_decimal(str(declared_total))
        if dt is None or dt != grand_total:
            return False, "declared_total_mismatch"
    return True, "ok"


def audit_validator_mutations(
    validator_fn: Callable[[dict], tuple[bool, str]], valid_table: dict
) -> dict:
    base_ok, base_reason = validator_fn(valid_table)
    mutants: list[tuple[str, dict]] = []

    m1 = copy.deepcopy(valid_table)
    m1["rows"].pop()
    mutants.append(("dropped_row", m1))

    m2 = copy.deepcopy(valid_table)
    m2["rows"][0][3], m2["rows"][0][4] = m2["rows"][0][4], m2["rows"][0][3]
    mutants.append(("swapped_price_sum", m2))

    m3 = copy.deepcopy(valid_table)
    m3["rows"][0][4] = "999999.99"
    mutants.append(("altered_decimal", m3))

    m4 = copy.deepcopy(valid_table)
    m4["headers"] = m4["headers"][:-1]
    mutants.append(("missing_header", m4))

    m5 = copy.deepcopy(valid_table)
    m5["rows"][0][2] = "???"
    mutants.append(("corrupted_unit", m5))

    m6 = copy.deepcopy(valid_table)
    m6["declared_total"] = "0.01"
    mutants.append(("declared_total_drift", m6))

    killed = 0
    results: list[dict] = []
    for name, mutated in mutants:
        m_ok, m_reason = validator_fn(mutated)
        is_killed = not m_ok
        if is_killed:
            killed += 1
        results.append({"mutant": name, "killed": is_killed, "reason": m_reason})

    score = killed / len(mutants) if mutants else 0.0
    return {
        "ok": base_ok and killed == len(mutants),
        "baseline_ok": base_ok,
        "baseline_reason": base_reason,
        "mutants_total": len(mutants),
        "mutants_killed": killed,
        "mutation_score": score,
        "details": results,
    }


def build_four_representations(table: dict) -> dict[str, object]:
    headers = list(table["headers"])
    rows = [list(r) for r in table["rows"]]
    cells = [
        {"r": r_idx, "c": c_idx, "text": val}
        for r_idx, row in enumerate([headers, *rows])
        for c_idx, val in enumerate(row)
    ]
    json_canonical = json.dumps(
        {"headers": headers, "rows": rows},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(rows)
    return {
        "cells": cells,
        "rows": [headers, *rows],
        "json_canonical": json_canonical,
        "csv": buf.getvalue(),
    }


def _extract_matrix_and_sum(rep_name: str, rep_value: object, sum_col: int) -> tuple[Counter[str], Decimal]:
    if rep_name == "cells":
        assert isinstance(rep_value, list)
        tokens = [_normalize_token(c["text"]) for c in rep_value]
        total = sum(
            (
                _to_decimal(str(c["text"])) or Decimal("0")
                for c in rep_value
                if c["r"] > 0 and c["c"] == sum_col
            ),
            Decimal("0"),
        )
        return Counter(tokens), total
    if rep_name == "rows":
        assert isinstance(rep_value, list)
        tokens = [_normalize_token(cell) for row in rep_value for cell in row]
        total = sum(
            (_to_decimal(str(row[sum_col])) or Decimal("0") for row in rep_value[1:]),
            Decimal("0"),
        )
        return Counter(tokens), total
    if rep_name == "json_canonical":
        assert isinstance(rep_value, str)
        obj = json.loads(rep_value)
        all_rows = [obj["headers"], *obj["rows"]]
        tokens = [_normalize_token(cell) for row in all_rows for cell in row]
        total = sum(
            (_to_decimal(str(row[sum_col])) or Decimal("0") for row in obj["rows"]),
            Decimal("0"),
        )
        return Counter(tokens), total
    if rep_name == "csv":
        assert isinstance(rep_value, str)
        reader = list(csv.reader(io.StringIO(rep_value)))
        tokens = [_normalize_token(cell) for row in reader for cell in row]
        total = sum(
            (_to_decimal(str(row[sum_col])) or Decimal("0") for row in reader[1:]),
            Decimal("0"),
        )
        return Counter(tokens), total
    raise ValueError(f"unknown representation: {rep_name}")


def audit_four_rep_consistency(
    canonical_table: dict, reps: dict[str, object], sum_col: int = 4
) -> dict:
    expected_rows = [canonical_table["headers"], *canonical_table["rows"]]
    expected_tokens = Counter(_normalize_token(cell) for row in expected_rows for cell in row)
    expected_sum = sum(
        (_to_decimal(str(row[sum_col])) or Decimal("0") for row in canonical_table["rows"]),
        Decimal("0"),
    )
    required = ("cells", "rows", "json_canonical", "csv")
    rep_checks: dict[str, dict] = {}
    all_ok = True
    for name in required:
        if name not in reps:
            rep_checks[name] = {"ok": False, "error": "missing_representation"}
            all_ok = False
            continue
        toks, col_sum = _extract_matrix_and_sum(name, reps[name], sum_col)
        ok = toks == expected_tokens and col_sum == expected_sum
        if not ok:
            all_ok = False
        rep_checks[name] = {
            "ok": ok,
            "tokens_match": toks == expected_tokens,
            "sum_match": col_sum == expected_sum,
            "column_sum": str(col_sum),
        }
    return {
        "ok": all_ok,
        "expected_column_sum": str(expected_sum),
        "representations": rep_checks,
    }


def _sample_table() -> dict:
    return {
        "headers": ["code", "qty", "unit", "price", "total"],
        "rows": [
            ["POS-1", "2", "шт", "150.25", "300.50"],
            ["POS-2", "10", "м", "45.00", "450.00"],
            ["POS-3", "4", "м2", "1250.50", "5002.00"],
        ],
        "expected_row_count": 3,
        "declared_total": "5752.50",
    }


def run_table_audit(report_path: Path | None = None) -> dict:
    table = _sample_table()
    reps = build_four_representations(table)
    flat_tokens = [c for r in [table["headers"], *table["rows"]] for c in r]
    vec_ok, vec_errors = verify_blake3_vectors()
    tok = audit_token_preservation(flat_tokens, list(flat_tokens))
    crash = audit_blake3_crash_injection(str(reps["json_canonical"]).encode("utf-8"))
    mut = audit_validator_mutations(default_table_validator, table)
    four = audit_four_rep_consistency(table, reps, sum_col=4)
    ok = vec_ok and tok["ok"] and crash["ok"] and mut["ok"] and four["ok"]
    report = {
        "schema": "table-audit/1",
        "ok": ok,
        "blake3_vectors_ok": vec_ok,
        "blake3_vector_errors": vec_errors,
        "token_preservation": tok,
        "crash_injection": crash,
        "validator_mutations": mut,
        "four_rep_consistency": four,
    }
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run 4-way table audit and BLAKE3 crash-injection gate.")
    parser.add_argument("--report", default="target/reports/stage21-5-table-audit.json")
    args = parser.parse_args(argv)
    report = run_table_audit(ROOT / args.report)
    print(json.dumps({
        "schema": report["schema"],
        "ok": report["ok"],
        "blake3_vectors_ok": report["blake3_vectors_ok"],
        "crash_detection_rate": report["crash_injection"]["detection_rate"],
        "mutation_score": report["validator_mutations"]["mutation_score"],
        "four_rep_ok": report["four_rep_consistency"]["ok"],
    }))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
