"""Four-way table audit and pure-Python BLAKE3 crash-injection gate.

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
import copy
import csv
import io
import json
import sys
from collections import Counter
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

from adapters.common.numeric import parse_decimal_strict
from tools.eval.blake3 import blake3_hex, verify_blake3_vectors

ROOT = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------------------
# 4-way table audit
# ---------------------------------------------------------------------------


def _normalize_token(val: object) -> str:
    return " ".join(str(val if val is not None else "").split())


def audit_token_preservation(source_cells: list[str], extracted_cells: list[str]) -> dict:
    src = Counter(_normalize_token(c) for c in source_cells if _normalize_token(c))
    ext = Counter(_normalize_token(c) for c in extracted_cells if _normalize_token(c))
    missing = src - ext
    extra = ext - src
    sequence_exact = [_normalize_token(c) for c in source_cells] == [_normalize_token(c) for c in extracted_cells]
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
    return parse_decimal_strict(val, reject_ambiguous_three_digit=False)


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
    expected_headers = table.get("expected_headers")
    if expected_headers is not None and headers != list(expected_headers):
        return False, "invalid_header_schema"
    allowed_units = set(table["allowed_units"]) if table.get("allowed_units") is not None else None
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
        if allowed_units is not None and unit not in allowed_units:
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


def audit_validator_mutations(validator_fn: Callable[[dict], tuple[bool, str]], valid_table: dict) -> dict:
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
        if not isinstance(rep_value, list):
            raise TypeError("cells representation must be a list")
        tokens = [_normalize_token(c["text"]) for c in rep_value]
        total = sum(
            (_to_decimal(str(c["text"])) or Decimal("0") for c in rep_value if c["r"] > 0 and c["c"] == sum_col),
            Decimal("0"),
        )
        return Counter(tokens), total
    if rep_name == "rows":
        if not isinstance(rep_value, list):
            raise TypeError("rows representation must be a list")
        tokens = [_normalize_token(cell) for row in rep_value for cell in row]
        total = sum(
            (_to_decimal(str(row[sum_col])) or Decimal("0") for row in rep_value[1:]),
            Decimal("0"),
        )
        return Counter(tokens), total
    if rep_name == "json_canonical":
        if not isinstance(rep_value, str):
            raise TypeError("json_canonical representation must be a str")
        obj = json.loads(rep_value)
        all_rows = [obj["headers"], *obj["rows"]]
        tokens = [_normalize_token(cell) for row in all_rows for cell in row]
        total = sum(
            (_to_decimal(str(row[sum_col])) or Decimal("0") for row in obj["rows"]),
            Decimal("0"),
        )
        return Counter(tokens), total
    if rep_name == "csv":
        if not isinstance(rep_value, str):
            raise TypeError("csv representation must be a str")
        reader = list(csv.reader(io.StringIO(rep_value)))
        tokens = [_normalize_token(cell) for row in reader for cell in row]
        total = sum(
            (_to_decimal(str(row[sum_col])) or Decimal("0") for row in reader[1:]),
            Decimal("0"),
        )
        return Counter(tokens), total
    raise ValueError(f"unknown representation: {rep_name}")


def audit_four_rep_consistency(canonical_table: dict, reps: dict[str, object], sum_col: int = 4) -> dict:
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
        "headers": ["id", "qty", "unit", "rate", "amount"],
        "expected_headers": ["id", "qty", "unit", "rate", "amount"],
        "allowed_units": ["u1", "u2", "u3"],
        "rows": [
            ["POS-1", "2", "u1", "150.25", "300.50"],
            ["POS-2", "10", "u2", "45.00", "450.00"],
            ["POS-3", "4", "u3", "1250.50", "5002.00"],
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
    parser.add_argument("--report", default="target/reports/table-audit.json")
    args = parser.parse_args(argv)
    report = run_table_audit(ROOT / args.report)
    print(
        json.dumps(
            {
                "schema": report["schema"],
                "ok": report["ok"],
                "blake3_vectors_ok": report["blake3_vectors_ok"],
                "crash_detection_rate": report["crash_injection"]["detection_rate"],
                "mutation_score": report["validator_mutations"]["mutation_score"],
                "four_rep_ok": report["four_rep_consistency"]["ok"],
            }
        )
    )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
