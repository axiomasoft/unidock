"""Offline XLSX profile. Originals and expected rows enter only after extraction."""
import argparse
from collections import Counter
from decimal import Decimal
from fractions import Fraction
from io import BytesIO
from itertools import groupby
import json
from pathlib import Path
import re

from adapters.host.workbook import Sheet, numeric
from benchmarks import batch
from benchmarks.corpus import ROOT, ARCHIVE, VERSION, scan, documents, unpack, check
from benchmarks.corpus_report import load
from ops.volumes import digest


def calculate(folder, row, columns):
    counts, candidates = Counter(), []
    path = folder / row["details"]
    check(re.fullmatch("[0-9a-f]{64}", row["id"]) and row["details"] == row["id"]+".jsonl" and
          digest(path) == row["pages_sha256"], "export")
    with path.open("rb") as stream:
        items = (item for line in stream for item in json.loads(line)["items"])
        for part, group in groupby(items, lambda item: item["address"]["part"]):
            if not part.startswith("sheet"):
                continue
            sheet = Sheet(group)
            counts["rows"] += len(sheet.rows)
            if columns and part == "sheet1":
                shape = ("number", "text", "text", "number", "number?", "number?")
                candidates = list(sheet.project(dict(zip(columns, shape, strict=True))))
            for key, cell in sheet.cells.items():
                if not cell["formula"]:
                    continue
                counts["formulas"] += 1
                result = sheet.calculate(key)
                counts["result_"+result.state] += 1
                if result.value is None:
                    continue
                counts["recalculated"] += 1
                counts["dependencies"] += len(result.dependencies)
                counts["translated"] += cell["master_cell"] not in (key, None)
                if result.state == "different":
                    delta = abs(numeric(cell["cache"]["lexeme"]) - result.value)
                    counts["different_below_1e_10"] += delta < Fraction(1, 10**10)
    return counts, candidates


def score(candidates, code, files, counts):
    labels = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
    gold = next(x["gold_path"] for x in labels if x["code"] == code)
    target = json.loads(files["evaluator/"+gold.removeprefix("resources/corpus/")], parse_float=Decimal)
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
            fields = dict(zip(batch.FIELDS, observed, strict=True))
            if all(observed[3:]):
                qty, rate, total = [numeric(t["value"].strip().replace(",", ".")) for t in observed[3:]]
                counts["product_equal" if qty*rate == total else "product_different"] += 1
                counts["product_delta_below_half_cent"] += abs(qty*rate - total) < Fraction(1, 200)
        for key in batch.FIELDS:
            truth = row.get(key)
            if truth in (None, ""):
                counts["extra"] += fields.get(key) is not None
                continue
            field = fields.get(key)
            state = "missing" if not field else "value" if field["value"] == str(truth) else "wrong"
            if state == "wrong" and key in ("quantity", "unit_price_curr", "total_price_curr"):
                delta = abs(numeric(field["value"].strip().replace(",", ".")) - numeric(str(truth)))
                counts["field_delta_below_1e_10"] += delta < Fraction(1, 10**10)
            counts[state] += 1
            outcomes.append(state)
    return outcomes


def measure(folder, reference, profiles):
    check(digest(reference) == json.loads((ROOT/"reports/17/regression.json").read_bytes())["report"],
          "stage 17 reference")
    control = load(reference)["independent"]
    index, files = scan(ARCHIVE, True)
    manifest, rows = batch.read_run(folder)
    sources = {d["code"]: d for d in documents(index) if d["format"] == "xlsx"}
    check(profiles.keys() <= sources.keys(), "unknown profile")
    results, totals, evaluated = {}, Counter(), []
    for row in rows:
        code = row["code"]
        if code not in sources:
            continue
        doc = sources[code]
        check(code not in results and all(row[k] == doc[k] for k in ("bytes", "sha", "format"))
              and row["state"] in ("partial", "stored"), "input mismatch")
        counts, candidates = calculate(folder, row, profiles.get(code))
        # Verify exported cell addresses, formula sources, string table, caches,
        # styles, merging and XML byte ranges independently of the projection.
        records = ((part, r) for part, r in batch.pages(folder, row) if part.startswith("sheet"))
        source = BytesIO(unpack(files["inputs/"+doc["path"]]))
        actual = batch.xlsx(source, records, row, files, control[code])
        check(all(counts[k] == actual[k] for k in ("rows", "formulas")), "coverage")
        counts["cells"] = actual["cells"]
        if code in profiles:
            outcomes = score(candidates, code, files, counts)
            evaluated.append(dict(code=code, accepted=True, complete=row["state"] == "stored", targets=outcomes,
                                  cells=actual["cells"], external_calls=0, false_confirmations=0))
        totals.update(counts)
        results[code] = counts
    check(results.keys() == sources.keys(), "missing books")
    return (dict(client=manifest["client"], corpus=VERSION, method="sheet/1", documents=results,
                 totals=totals, columns=profiles, confirmed=0),
            dict(scope="probe", run="sheet18", modes=dict(code=evaluated)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("reference", type=Path)
    parser.add_argument("--columns", action="append", default=[], metavar="CODE=ABCDEF")
    parser.add_argument("--progress", type=Path)
    args = parser.parse_args()
    profiles = dict(token.split("=", 1) for token in args.columns)
    check(len(profiles) == len(args.columns) and all(re.fullmatch("[A-Z]{6}", p) and len(set(p)) == 6
                                                    for p in profiles.values()), "layout")
    data, series = measure(args.folder, args.reference, profiles)
    if args.progress:
        check(profiles, "missing profile")
        with args.progress.open("x") as stream:
            print(json.dumps(series, sort_keys=True), file=stream)
    print(json.dumps(data, sort_keys=True, indent=2))
