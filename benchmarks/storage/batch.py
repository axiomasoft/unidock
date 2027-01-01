"""Offline cross-check of D18 exports. Publish counters only, never private observations."""

import argparse
import csv
import json
import posixpath
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from decimal import Decimal
from itertools import groupby
from pathlib import Path

import olefile

from benchmarks.corpus import ARCHIVE, ROOT, check, documents, encode, prepare, scan, sha
from benchmarks.corpus.report import load
from benchmarks.corpus.score import compare
from benchmarks.office import biff_check, office_check
from benchmarks.storage.verify_capacity_report import regression
from ops.volumes import digest

PUBLIC = ROOT / "target/reports/batch"
FIELDS = ("source_position_number", "name", "unit", "quantity", "unit_price_curr", "total_price_curr")


def projection(cells, labels, columns):
    """Diagnostic only. How many whole labelled rows have a unique literal witness?"""
    observed: defaultdict[str, dict[str, str | None]] = defaultdict(dict)
    for (part, ref), (cell, text) in cells.items():
        key = ref.rstrip("0123456789")
        if part == "sheet1" and key in columns:
            observed[ref[len(key) :]][key] = text if text is not None else cell["cache"].get("lexeme")
    hits: Counter[str] = Counter()
    witnesses: set[str] = set()
    for estimate in labels["estimates"]:
        for label in estimate["rows"]:
            values = {k: str(label[f]) for k, f in zip(columns, FIELDS, strict=True) if label.get(f) not in (None, "")}
            candidates = [
                i for i, row in observed.items() if values and all(row.get(k) == v for k, v in values.items())
            ]
            hits["rows"] += 1
            if len(candidates) == 1:
                hits["unique_rows"] += 1
                hits["fields_in_unique_rows"] += len(values)
                witnesses.add(candidates[0])
            elif candidates:
                hits["ambiguous"] += 1
    return dict(
        columns=columns,
        rows=hits["rows"],
        unique=hits["unique_rows"],
        ambiguous=hits["ambiguous"],
        unmatched=hits["rows"] - hits["unique_rows"] - hits["ambiguous"],
        distinct=len(witnesses),
        fields=hits["fields_in_unique_rows"],
    )


def pages(folder, row):
    file = folder / row["details"]
    check(
        file.name == row["id"] + ".jsonl" and file.parent == folder and digest(file) == row["pages_sha256"],
        "page digest",
    )
    seen = set()
    i = 0
    with file.open("rb") as stream:
        for i, line in enumerate(stream, 1):
            page = json.loads(line)
            part = page["part"]
            check(
                part == row["parts"][part["ordinal"]] and (page["next"] is None) == (i == row["pages"]), "page sequence"
            )
            for item in page["items"]:
                addr, value = item["address"], item["value"]
                check(
                    addr["rev"] == row["receipt"]["rev"]
                    and addr["part"] == part["id"]
                    and addr["snap"] == row["snap"]
                    and addr["space"] == row["space"]
                    and addr["selector"] == dict(kind="record", path=[str(value["row"])])
                    and encode(addr) not in seen,
                    "wrong or repeated address",
                )
                seen.add(encode(addr))
                yield part["id"], value
    check(len(seen) == row["items"] and i == row["pages"], "truncated export")


def xlsx(source, records, row, files, reference, *, columns_map=None):
    code = row["code"]
    common = "evaluator/common/gold/" + code + ".json"
    cols = (columns_map or {}).get(code)
    cells = {}
    counts: Counter[str] = Counter()
    with zipfile.ZipFile(source) as book:
        rels = ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))  # noqa: S314  # local corpus fixture XML
        targets = {r.attrib["Id"]: posixpath.join("xl", r.attrib["Target"]).lstrip("/") for r in rels}
        sst = []
        for rel in rels:
            if rel.attrib["Type"].endswith("/sharedStrings"):
                sst = [office_check.string(x) for x in ET.fromstring(book.read(targets[rel.attrib["Id"]]))]  # noqa: S314
        xml = ET.fromstring(book.read("xl/workbook.xml"))  # noqa: S314  # local corpus fixture XML
        sheets = xml.findall(f"{office_check.MAIN}sheets/{office_check.MAIN}sheet")
        groups = groupby(records, lambda r: r[0])
        group = next(groups, None)
        for i, sheet in enumerate(sheets, 1):
            pid = f"sheet{i}"
            part = row["parts"][i - 1]
            check(
                part["id"] == pid
                and part["name"] == sheet.get("name")
                and part["visibility"] == sheet.get("state", "visible"),
                "worksheet",
            )
            loc = dict(part=pid, visibility=part["visibility"], path=targets[sheet.attrib[office_check.REL + "id"]])
            sheet_rows = group[1] if group is not None and group[0] == pid else None

            def values(items, _pid=pid):
                for _, value in items:
                    if cols or common in files:
                        for ref, cell in value["cells"].items():
                            cells[_pid, ref] = cell, value["strings"].get(ref)
                    yield value

            office_check.rows(book, loc, sst, values(sheet_rows if sheet_rows is not None else ()), counts)
            if sheet_rows is not None:
                group = next(groups, None)
        check(group is None, "unexpected sheet")
    check(all(reference[k] == v for k, v in counts.items()), "XML inventory")
    result = {k: counts[k] for k in ("cells", "rows", "formulas", "present", "absent")}
    if common in files:
        stats, issues = compare(json.loads(files[common], parse_float=Decimal)["parts"], cells)
        check(not issues, "XLSX landmark")
        result["landmarks"] = stats["correct"]
    if cols:
        fixtures = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
        path = next(x["gold_path"] for x in fixtures if x["code"] == code)
        result["projection"] = projection(
            cells, json.loads(files["evaluator/" + path.removeprefix("resources/corpus/")], parse_float=Decimal), cols
        )
    return result


def technical(source, folder, row, files, reference, *, columns_map=None):
    records = pages(folder, row)
    if row["format"] == "xlsx":
        return xlsx(source, records, row, files, reference["independent"][row["code"]], columns_map=columns_map)
    if row["format"] == "xls":
        with olefile.OleFileIO(str(source)) as file:
            raw = file.openstream("Workbook").read()
        sheets, _, _, labels = biff_check.expected(raw)
        counts = Counter(
            biff=len(labels),
            blank=sum(v[2] == "blank" for v in labels.values()),
            formulas=sum(v[5] is not None for v in labels.values()),
        )
        for part, value in records:
            for ref in value["cells"]:
                check(
                    biff_check.matches(value, ref, labels.pop((part, ref)), raw, sheets[part]["merge_spans"]),
                    "BIFF cell",
                )
        check(not labels, "missing BIFF cells")
        return counts
    for _ in records:
        pass
    return {}


def gsfx(source):
    # Only for the two pinned fixtures. No extraction to disk or child deliveries.
    with zipfile.ZipFile(source) as z:
        members = z.infolist()
        (xml,) = (m for m in members if m.filename.endswith(".xml"))
        check(xml.file_size < 1 << 20, "XML bound")
        return dict(
            members=len(members),
            expanded=sum(m.file_size for m in members),
            ordinal=members.index(xml),
            xml_bytes=xml.file_size,
            positions=sum(1 for _ in ET.fromstring(z.read(xml)).iter("Position")),  # noqa: S314  # local fixture XML
        )


def read_run(folder):
    manifest = json.loads((folder / "inventory.json").read_bytes())
    rows = [json.loads(line) for line in (folder / "results.jsonl").read_bytes().splitlines()]
    for entry, row in zip(manifest["entries"], rows, strict=True):
        check(all(row[k] == v for k, v in entry.items()) and row["protocol"] == "batch/1", "inventory")
    return manifest, rows


def summarize(before, after, first, second, out, *, columns_map=None):
    index, files = scan(ARCHIVE, True)
    base = prepare()
    old, new = load(before), load(after)
    check(old["protocol"] == "native-regression/2" and new["protocol"] == "native-regression/3", "versions")
    check(old["independent"] == new["independent"] and old["biff"] == new["biff"], "physical inventory")
    runs = []
    for path, report in [(before, old), (after, new)]:
        run = regression(path, report["images"])
        run.update(project=report["project"], images=report["images"], protocol=report["protocol"])
        for metrics, turn in zip(run["passes"], report["passes"], strict=True):
            metrics.update(seconds=turn["seconds"], replays=turn["metrics"]["replays"])
        runs.append(run)
    a, left = read_run(first)
    b, right = read_run(second)
    check(a["project"] == b["project"] and a["client"] == b["client"] == new["images"][0], "client")
    totals: Counter[str] = Counter()
    groups: defaultdict[str, Counter[str]] = defaultdict(Counter)
    details, diagnostics = [], {}
    for doc, previous, current, x, y in zip(documents(index), old["rows"], new["rows"], left, right, strict=True):
        code = doc["code"]
        for r in (previous, current, x, y):
            check(all(r[k] == doc[k] for k in ("sha", "code", "bytes")), "wrong source")
        check(x["group"] == doc["group"] and x["path"] == doc["file"] and x["declared"] == doc["format"], "source path")
        check(
            x == dict(y, replay=x["replay"], seconds=x["seconds"])
            and not x["replay"]
            and y["replay"] == bool(x["receipt"]),
            "unstable delivery",
        )
        stats = current["stats"]
        expected = "stored" if stats["all_parts_read"] else ("partial" if stats["sealed"] else "refused")
        check(x["state"] == expected and previous["result"] == current["result"], "result")
        source = base / doc["file"]
        measurement = {}
        check(x["id"] == sha(b"batch/1\0corpus\0" + doc["file"].encode() + b"\0" + doc["sha"].encode()), "occurrence")
        if x["receipt"]:
            check(x["expected"] == len(x["parts"]) and x["inventory"] == "complete", "unknown inventory")
            check(
                [[p[k] for k in ("id", "state", "reason", "blocks")] for p in x["parts"]]
                == current["snapshot"]["parts"]
                == previous["snapshot"]["parts"],
                "parts",
            )
            check(digest(second / (x["id"] + ".jsonl")) == x["pages_sha256"], "address/value replay")
            measurement = technical(source, first, x, files, new, columns_map=columns_map)
            check(measurement.get("biff", measurement.get("landmarks", 0)) == stats["correct"], "technical")
        else:
            check(x["reason"] == current["result"] and x["expected"] is None and not x.get("details"), "refusal")
        if doc["format"] == "gsfx":
            diagnostics[code] = gsfx(source)
        if "projection" in measurement:
            diagnostics[code] = measurement.pop("projection")
        for group in (x["group"], x["group"] + "/" + doc["format"]):
            groups[group][expected] += 1
        why = [p["id"] + "=" + p["reason"] for p in x["parts"] if p["reason"]]
        verification = (
            "BIFF"
            if "biff" in measurement
            else "XML+labels"
            if "landmarks" in measurement
            else "XML"
            if "cells" in measurement
            else "no_reference"
            if x["receipt"]
            else "not_read"
        )
        details.append(
            dict(
                code=code,
                group=doc["group"],
                declared=doc["format"],
                detected=x["format"],
                before=previous["result"],
                after=current["result"],
                client=expected,
                stage=x["stage"],
                technical=verification,
                reasons=x["reason"] or " ".join(why),
                known=x["known"],
                expected=x["expected"],
                **x["counts"],
                pages=x.get("pages", 0),
                items=x.get("items", 0),
                **{
                    k: measurement.get(k)
                    for k in ("cells", "rows", "present", "absent", "formulas", "landmarks", "biff", "blank")
                },
                fields=stats["estimate_fields"] if stats["labeled"] else None,
                subject="disabled" if stats["labeled"] else "no_reference",
                first_s=x["seconds"],
                repeat_s=y["seconds"],
            )
        )
        totals.update(measurement)
        totals.update(
            pages=x.get("pages", 0),
            items=x.get("items", 0),
            repeated=int(y["replay"]),
            targets=stats["estimate_fields"],
            labelled=stats["labeled"],
            **x["counts"],
        )
    data = dict(
        protocol="batch-comparison/1",
        project=a["project"],
        totals=totals,
        groups=groups,
        diagnostics=diagnostics,
        analysis="disabled",
        series=[
            dict(sha256=digest(path / "results.jsonl"), seconds=round(sum(x["seconds"] for x in rows), 3))
            for path, rows in [(first, left), (second, right)]
        ],
    )
    validate(data, runs)
    out.mkdir(parents=True, exist_ok=True)
    for name, result in (("batch", data), ("regression", runs)):
        (out / (name + ".json")).write_text(json.dumps(result, indent=2) + "\n")
    with (out / "files.csv").open("w") as stream:
        writer = csv.DictWriter(stream, fieldnames=details[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(details)


def check_files():
    with (PUBLIC / "files.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    data = json.loads((PUBLIC / "batch.json").read_bytes())
    totals: Counter[str] = Counter()
    groups: defaultdict[str, Counter[str]] = defaultdict(Counter)
    index = json.loads((ARCHIVE / "index.json").read_bytes())
    for doc, row in zip(documents(index), rows, strict=True):
        check((row["code"], row["group"], row["declared"]) == (doc["code"], doc["group"], doc["format"]), "file list")
        check(row["before"] == row["after"] and (row["after"] == "accepted") == bool(row["expected"]), "result changed")
        check((row["client"] == "stored") == (row["stored"] == row["expected"]), "false completeness")
        check(row["client"] == "stored" or row["reasons"], "missing reason")
        for group in (doc["group"], doc["group"] + "/" + doc["format"]):
            groups[group][row["client"]] += 1
        for key in (
            "stored",
            "gap",
            "empty",
            "pages",
            "items",
            "cells",
            "rows",
            "present",
            "absent",
            "formulas",
            "landmarks",
            "biff",
            "blank",
        ):
            totals[key] += int(row[key] or 0)
        totals.update(
            targets=int(row["fields"] or 0), labelled=int(bool(row["fields"])), repeated=int(row["after"] == "accepted")
        )
    check(totals == data["totals"] and groups == data["groups"], "inconsistent totals")


def validate(data, runs, reference_path=ROOT / "benchmarks/baseline/regression.json"):
    loaded = json.loads(Path(reference_path).read_bytes())
    reference = loaded[-1] if isinstance(loaded, list) else loaded["regression"]
    pins = json.loads((PUBLIC / "tools.json").read_bytes())
    check(len(runs) == 2 and runs[0]["project"] != runs[1]["project"], "two installations")
    check(
        [r["protocol"] for r in runs] == ["native-regression/2", "native-regression/3"]
        and runs[0]["tools_sha256"] == reference["tools_sha256"],
        "control version",
    )
    check(data["protocol"] == "batch-comparison/1" and data["analysis"] == "disabled", "analysis")
    for run in runs:
        pin = pins[run["protocol"]]
        check(run["tools_sha256"] == sha(encode(pin["tools"])) == pin["sha256"], "tool identity")
        check(
            all(run[k] == v for k, v in reference.items() if k not in ("passes", "tools_sha256", "report_sha256")),
            "15 regression",
        )
        check([p["replays"] for p in run["passes"]] == [0, 51], "replay count")
    for k, v in dict(
        landmarks=796, biff=64394, blank=61229, targets=5647, labelled=32, repeated=51, gap=55, empty=6, stored=99
    ).items():
        check(data["totals"][k] == v, k)
    check(
        data["groups"]["common"] == dict(stored=13, refused=7)
        and data["groups"]["estimates"] == dict(stored=13, partial=25, refused=13),
        "groups",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summarize", nargs=4, type=Path, metavar=("BEFORE", "AFTER", "FIRST", "REPEAT"))
    parser.add_argument("--columns", type=Path, default=None, help="Optional JSON mapping doc code -> column letters")
    parser.add_argument("--out", type=Path, default=ROOT / "target/comparison")
    args = parser.parse_args()
    if args.summarize:
        columns_map = json.loads(args.columns.read_text(encoding="utf-8")) if args.columns else {}
        before, after, first, second = args.summarize
        summarize(before, after, first, second, args.out, columns_map=columns_map)
    else:
        check_files()
        validate(
            json.loads((PUBLIC / "batch.json").read_bytes()), json.loads((PUBLIC / "regression.json").read_bytes())
        )
    print("PASS batch/1, 71 inputs, D18 replay, XLSX and BIFF")
