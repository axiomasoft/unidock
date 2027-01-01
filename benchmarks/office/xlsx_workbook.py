"""Offline XLSX profile. Originals and expected rows enter only after extraction."""

import argparse
import json
import re
from collections import Counter
from decimal import Decimal
from fractions import Fraction
from io import BytesIO
from itertools import groupby
from pathlib import Path

from adapters.host.projections.workbook import Sheet, numeric
from benchmarks.corpus import ARCHIVE, ROOT, VERSION, check, documents, scan, unpack
from benchmarks.corpus.report import load
from benchmarks.storage import batch
from ops.volumes import digest

DEFAULT_SHAPE = ("number", "text", "text", "number", "number?", "number?")


def parse_profile(spec):
    """Accept legacy CODE=ABCDEF or typed CODE=sheet1:field=COL:type,..."""
    if re.fullmatch("[A-Z]{6}", spec) and len(set(spec)) == 6:
        return dict(part="sheet1", fields=batch.FIELDS, layout=dict(zip(spec, DEFAULT_SHAPE, strict=True)))
    part, sep, mapping = spec.partition(":")
    check(sep and re.fullmatch(r"sheet[1-9][0-9]*", part), "profile part")
    fields, layout = [], {}
    for entry in mapping.split(","):
        field, eq, col_type = entry.partition("=")
        col, colon, kind = col_type.partition(":")
        check(
            eq
            and colon
            and field in batch.FIELDS
            and field not in fields
            and re.fullmatch("[A-Z]{1,3}", col)
            and col not in layout
            and kind in ("text", "number", "code", "text?", "number?", "code?"),
            "profile entry",
        )
        fields.append(field)
        layout[col] = kind
    check(bool(fields), "empty profile")
    return dict(part=part, fields=tuple(fields), layout=layout)


def calculate(folder, row, profile):
    counts: Counter[str] = Counter()
    candidates = []
    path = folder / row["details"]
    check(
        re.fullmatch("[0-9a-f]{64}", row["id"])
        and row["details"] == row["id"] + ".jsonl"
        and digest(path) == row["pages_sha256"],
        "export",
    )
    with path.open("rb") as stream:
        items = (item for line in stream for item in json.loads(line)["items"])
        for part, group in groupby(items, lambda item: item["address"]["part"]):
            if not part.startswith("sheet"):
                continue
            sheet = Sheet(group)
            counts["rows"] += len(sheet.rows)
            if profile and part == profile["part"]:
                candidates = list(sheet.project(profile["layout"]))
            for key, cell in sheet.cells.items():
                if not cell["formula"]:
                    continue
                counts["formulas"] += 1
                result = sheet.calculate(key)
                counts["result_" + result.state] += 1
                if result.value is None:
                    continue
                counts["recalculated"] += 1
                counts["dependencies"] += len(result.dependencies)
                counts["translated"] += cell["master_cell"] not in (key, None)
                if result.state == "different":
                    delta = abs(numeric(cell["cache"]["lexeme"]) - result.value)
                    counts["different_below_1e_10"] += delta < Fraction(1, 10**10)
    return counts, candidates


def score(candidates, profile, code, files, counts):
    labels = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
    gold = next(x["gold_path"] for x in labels if x["code"] == code)
    target = json.loads(files["evaluator/" + gold.removeprefix("resources/corpus/")], parse_float=Decimal)
    rows = [r for es in target["estimates"] for r in es["rows"]]
    counts["candidates"] = len(candidates)
    counts["items"] = sum(row["row_type"] == "item" for row in rows)
    # Strict order, never match by looking up a label or price. Abstain on ambiguous cardinality.
    selected = iter(candidates) if len(candidates) == counts["items"] else None
    outcomes = []
    for row in rows:
        fields = {}
        if selected and row["row_type"] == "item":
            _, observed = next(selected)
            fields = dict(zip(profile["fields"], observed, strict=True))
            if all(fields.get(k) for k in ("quantity", "unit_price_curr", "total_price_curr")):
                qty, rate, total = [
                    numeric(fields[k]["value"].strip().replace(",", "."))
                    for k in ("quantity", "unit_price_curr", "total_price_curr")
                ]
                counts["product_equal" if qty * rate == total else "product_different"] += 1
                counts["product_delta_below_half_cent"] += abs(qty * rate - total) < Fraction(1, 200)
        for key in batch.FIELDS:
            truth = row.get(key)
            if truth in (None, ""):
                counts["extra"] += fields.get(key) is not None
                continue
            field = fields.get(key)
            state = "missing" if not field else "value" if field["value"] == str(truth) else "wrong"
            if field is not None and state == "wrong" and key in ("quantity", "unit_price_curr", "total_price_curr"):
                delta = abs(numeric(field["value"].strip().replace(",", ".")) - numeric(str(truth)))
                counts["field_delta_below_1e_10"] += delta < Fraction(1, 10**10)
            counts[state] += 1
            outcomes.append(state)
    return outcomes


def measure(folder, reference, profiles):
    check(
        digest(reference) == json.loads((ROOT / "benchmarks/baseline/regression.json").read_bytes())["report"],
        "stage 17 reference",
    )
    control = load(reference)["independent"]
    index, files = scan(ARCHIVE, True)
    manifest, rows = batch.read_run(folder)
    sources = {d["code"]: d for d in documents(index) if d["format"] == "xlsx"}
    check(profiles.keys() <= sources.keys(), "unknown profile")
    parsed = {code: parse_profile(spec) for code, spec in profiles.items()}
    results, evaluated = {}, []
    totals: Counter[str] = Counter()
    for row in rows:
        code = row["code"]
        if code not in sources:
            continue
        doc = sources[code]
        check(
            code not in results
            and all(row[k] == doc[k] for k in ("bytes", "sha", "format"))
            and row["state"] in ("partial", "stored"),
            "input mismatch",
        )
        profile = parsed.get(code)
        counts, candidates = calculate(folder, row, profile)
        # Verify exported cell addresses, formula sources, string table, caches,
        # styles, merging and XML byte ranges independently of the projection.
        records = ((part, r) for part, r in batch.pages(folder, row) if part.startswith("sheet"))
        source = BytesIO(unpack(files["inputs/" + doc["path"]]))
        actual = batch.xlsx(source, records, row, files, control[code])
        check(all(counts[k] == actual[k] for k in ("rows", "formulas")), "coverage")
        counts["cells"] = actual["cells"]
        if profile:
            outcomes = score(candidates, profile, code, files, counts)
            evaluated.append(
                dict(
                    code=code,
                    accepted=True,
                    complete=row["state"] == "stored",
                    targets=outcomes,
                    cells=actual["cells"],
                    external_calls=0,
                    false_confirmations=0,
                )
            )
        totals.update(counts)
        results[code] = counts
    check(results.keys() == sources.keys(), "missing books")
    return (
        dict(
            client=manifest["client"],
            corpus=VERSION,
            method="sheet/1",
            documents=results,
            totals=totals,
            columns=profiles,
            confirmed=0,
        ),
        dict(scope="probe", run="xlsx_workbook", modes=dict(code=evaluated)),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--columns", action="append", default=[], metavar="CODE=SPEC")
    parser.add_argument("--progress", type=Path)
    args = parser.parse_args()
    profiles = dict(token.split("=", 1) for token in args.columns)
    check(len(profiles) == len(args.columns), "duplicate profile")
    data, series = measure(args.folder, args.reference, profiles)
    if args.progress:
        check(profiles, "missing profile")
        args.progress.write_text(json.dumps(series, sort_keys=True) + "\n")
    print(json.dumps(data, sort_keys=True, indent=2))
