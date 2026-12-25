"""Offline DOCX table projection evaluation over a D18 export. No originals enter the projector."""
import argparse
from collections import Counter
from decimal import Decimal
import json
from pathlib import Path
import re

from adapters.host.projections.docx_tables import extract_tables, project_rows
from adapters.host.projections.tables import decimal
from benchmarks.storage import batch
from benchmarks.corpus import ARCHIVE, VERSION, check, documents, scan
from ops.volumes import digest

_ESTIMATE_HEADER = (
    ("№", "позиц"),
    ("наименование",),
    ("ед", "изм"),
    ("кол", "объем", "объём"),
    ("цена", "расцен", "стоимость"),
    ("стоимость", "сумма", "всего"),
)
_ESTIMATE_FIELDS = (
    "source_position_number",
    "name",
    "unit",
    "quantity",
    "unit_price_curr",
    "total_price_curr",
)


def _matches(field, observed, expected):
    if field in ("quantity", "unit_price_curr", "total_price_curr"):
        dv = decimal(observed)
        return dv is not None and dv == Decimal(str(expected))
    return " ".join(observed.split()) == " ".join(str(expected).split())


def measure(folder):
    index, files = scan(ARCHIVE, True)
    by_sha = {d["sha"]: d for d in documents(index)}
    fixtures = {
        f["code"]: f["gold_path"]
        for f in json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
        if f.get("gold_path")
    }
    manifest, rows = batch.read_run(folder)
    evaluated, details = [], {}
    for row in rows:
        doc = by_sha[row["sha"]]
        if doc["format"] != "docx":
            continue
        code = doc["code"]
        path = folder / row["details"]
        check(re.fullmatch("[0-9a-f]{64}", row["id"]) and row["details"] == row["id"] + ".jsonl"
              and digest(path) == row["pages_sha256"], "export")
        with path.open("rb") as stream:
            by_part = {}
            for line in stream:
                for it in json.loads(line)["items"]:
                    p = it["address"]["part"]
                    if p.startswith("part"):
                        by_part.setdefault(p, []).append(it)
        tables = [t for p in sorted(by_part, key=lambda x: int(x[4:])) for t in extract_tables(by_part[p])]
        projected = project_rows(tables, header=_ESTIMATE_HEADER, fields=_ESTIMATE_FIELDS)
        counts = Counter(tables=len(tables), projected_items=len(projected))
        if code not in fixtures:
            details[code] = dict(counts, negative=code.startswith(("NEG-", "TERM-")),
                                 proposals=len(projected))
            if code.startswith(("NEG-", "TERM-")):
                check(len(projected) == 0, f"unexpected proposal in {code}")
            evaluated.append(dict(code=code, accepted=True, complete=row["state"] == "stored",
                                  targets=[], external_calls=0, false_confirmations=0))
            continue
        labels = json.loads(files["evaluator/" + fixtures[code].removeprefix("resources/corpus/")], parse_float=Decimal)
        gold_rows = [r for es in labels["estimates"] for r in es["rows"]]
        n_items = sum(r.get("row_type") == "item" for r in gold_rows)
        selected = iter(projected) if len(projected) == n_items else None
        outcomes = []
        for grow in gold_rows:
            extracted = next(selected) if (selected and grow.get("row_type") == "item") else {}
            for key in batch.FIELDS:
                truth = grow.get(key)
                if truth in (None, ""):
                    continue
                if key not in extracted:
                    state = "missing"
                elif _matches(key, extracted[key], truth):
                    state = "value"
                else:
                    state = "wrong"
                counts[state] += 1
                outcomes.append(state)
        details[code] = dict(counts, gold_items=n_items, negative=False)
        evaluated.append(dict(code=code, accepted=True, complete=row["state"] == "stored",
                              targets=outcomes, external_calls=0, false_confirmations=0))
    check(details, "no docx documents")
    return dict(scope="probe", run="docx_tables", modes=dict(code=evaluated)), dict(
        client=manifest["client"], corpus=VERSION, method="docx-tables/1", documents=details, confirmed=0
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--progress", type=Path)
    args = parser.parse_args()
    series, summary = measure(args.folder)
    if args.progress:
        args.progress.write_text(json.dumps(series, indent=2, sort_keys=True) + "\n")
    print(json.dumps(summary, indent=2, sort_keys=True))
