"""Offline comparison of closed D18 exports. Publish only per-source counts."""

import argparse
import csv
import json
import struct
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from benchmarks.corpus import ARCHIVE, ROOT, check, documents, prepare, scan
from benchmarks.corpus.regression import scores, verify
from benchmarks.corpus.report import load
from benchmarks.corpus.score import column
from benchmarks.storage import batch
from ops.volumes import digest


def positions(source, records, files, code):
    with zipfile.ZipFile(source) as archive:
        member = archive.infolist()[1]
        check(member.filename == "Data.xml", "member")
        root = ET.fromstring(archive.read(member))  # noqa: S314  # local corpus fixture XML
    expected = [
        (f"/Document[1]/Chapters[1]/Chapter[{i}]/Position[{j}]", node.attrib)
        for i, chapter in enumerate(root.findall("./Chapters/Chapter"), 1)
        for j, node in enumerate(chapter.findall("Position"), 1)
    ]
    check(len(expected) == (110 if code.endswith("001") else 400), "positions")
    observed = {}
    for (part, row), (path, attrs) in zip(records, expected, strict=True):
        check(
            part == "part2"
            and row["member"] == 1
            and row["tag"] == "Position"
            and row["path"] == path
            and row["attributes"] == attrs,
            "GSFX value or address",
        )
        number = row["attributes"]["Number"]
        check(number and number not in observed, "duplicate position")
        observed[number] = row["attributes"]
    # Join only on a unique position number. Do not select candidates by name or unit.
    fixtures = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
    gold = next(x["gold_path"] for x in fixtures if x["code"] == code)
    labels = json.loads(files["evaluator/" + gold.removeprefix("resources/corpus/")], parse_float=Decimal)
    result = Counter(positions=len(expected))
    for estimate in labels["estimates"]:
        for label in estimate["rows"]:
            result["fields"] += sum(label.get(k) not in (None, "") for k in batch.FIELDS)
            if label["row_type"] == "section_header":
                result["headers"] += 1
                continue
            check(label["row_type"] == "item", "unexpected row")
            attrs = observed.pop(str(label["source_position_number"]))
            result["numbers"] += 1
            result["names"] += attrs.get("Caption") == label["name"]
            result["units"] += attrs.get("Units") == label["unit"]
    check(not observed, "extra position")
    return result


def drawing(source, records):
    def nodes(element, parent="", ordinal=1):
        ns, tag = element.tag[1:].split("}")
        path = f"{parent}/{tag}[{ordinal}]"
        seen: Counter[str] = Counter()
        for child in element:
            seen[child.tag] += 1
            yield from nodes(child, path, seen[child.tag])
        attrs = {k.replace(batch.office_check.REL, "r:"): v for k, v in element.attrib.items()}
        attrs.update(declarations[element])
        yield path, ns, attrs, (element.text or "") + "".join(c.tail or "" for c in element)

    count = 0
    with zipfile.ZipFile(source) as archive:
        for index in (5, 10):
            member = archive.infolist()[index]
            raw = archive.read(member)
            parser = ET.iterparse(BytesIO(raw), events=("start-ns", "start"))  # noqa: S314  # local corpus fixture XML
            declarations, pending = {}, {}
            root = None
            for event, node in parser:
                if event == "start-ns":
                    prefix, uri = node
                    pending["xmlns:" + prefix if prefix else "xmlns"] = uri
                else:
                    if root is None:
                        root = node
                    declarations[node], pending = pending, {}
            if root is None:
                raise ValueError("drawing root missing")
            for path, ns, attrs, text in nodes(root):
                part, row = next(records)
                start, end = row["range"]
                check(
                    part == f"member{index}"
                    and row["member"] == index
                    and row["path"] == path
                    and row["namespace"] == ns
                    and row["text"] == text
                    and row["attributes"] == attrs
                    and raw[start:end].startswith(b"<")
                    and raw[start:end].endswith(b">"),
                    "drawing XML",
                )
                count += 1
    check(next(records, None) is None, "extra drawing")
    return count


def references(row):
    # The unmodified BIFF checker separately verifies token bytes against Workbook.
    mapping = row.pop("local_refs", {})
    for cell, refs in mapping.items():
        raw = bytes.fromhex(row["cells"][cell]["formula"]["attributes"]["tokens"])
        for ref in refs:
            start, end = ref["range"]
            token = raw[start:end]
            check(token[0] in (0x44, 0x25), "nonlocal reference")
            count = 1 if token[0] == 0x44 else 2
            coords = struct.unpack("<" + "HH" * count, token[1:])
            for r, c, point in zip(coords[:count], coords[count:], ref["endpoints"], strict=True):
                check(
                    point
                    == dict(
                        cell=column((c & 255) + 1) + str(r + 1),
                        relative_col=bool(c & 16384),
                        relative_row=bool(c & 32768),
                    ),
                    "BIFF reference",
                )
    return len(mapping), sum(map(len, mapping.values()))


def compare(old, new, left, right, source, files, control):
    code = right["code"]
    records = batch.pages(new, right)
    if right["format"] == "gsfx":
        return positions(source, records, files, code)
    if right["format"] == "pdf" and right["stage"] == "ingest" and left["stage"] == "limit":
        check(not right["receipt"], "pdf boundary")
    if not left["receipt"]:
        check(not right["receipt"] and right["reason"] == left["reason"], "refusal")
        return Counter()
    check(right["receipt"] and left["format"] == right["format"], "lost input")
    drawing_book = any(
        a["id"] in ("member5", "member10") and a["state"] == "gap" and b["state"] == "stored"
        for a, b in zip(left["parts"], right["parts"], strict=True)
    )
    for a, b in zip(left["parts"], right["parts"], strict=True):
        if drawing_book and a["id"] in ("member5", "member10"):
            check(a["state"] == "gap" and b["state"] == "stored", "drawing part")
        else:
            check(a == b, "part changed")
    result: Counter[str] = Counter()
    for part, original in batch.pages(old, left):
        pid, row = next(records)
        if right["format"] == "xls":
            formulas, refs = references(row)
            result.update(projected=formulas, refs=refs)
        check(pid == part and row == original, "old record changed")
        result["retained"] += 1
    if drawing_book:
        result["nodes"] = drawing(source, records)
    else:
        check(next(records, None) is None, "extra row")
    if right["format"] in ("xlsx", "xls"):
        if drawing_book:
            # Feed only worksheet rows to the unchanged stage 16 evaluator.
            sheets = (r for r in batch.pages(new, right) if r[0].startswith("sheet"))
            stats = batch.xlsx(source, sheets, right, files, control["independent"][code])
        else:
            stats = batch.technical(source, new, right, files, control)
        stats.pop("projection", None)
        result.update(stats)
    return result


def addresses(folder, row):
    with (folder / row["details"]).open("rb") as stream:
        for line in stream:
            for item in json.loads(line)["items"]:
                addr = item["address"]
                part = addr["part"]
                prefix = "" if part == "sheet1" else part + "-"
                check(addr["v"] == 1 and addr["ref"] == prefix + "row" + str(item["value"]["row"]), "record anchor")


def native(before, after, baseline_path=ROOT / "benchmarks/baseline/regression.json"):
    reference = json.loads(Path(baseline_path).read_bytes())["regression"]
    verify(before, reference)
    verify(after, reference)
    control, current = load(before), load(after)
    check(
        current["protocol"] == "native-regression/4"
        and control["protocol"] == "native-regression/3"
        and current["runtime"] == dict(sender=12 << 20, local_capacity_bytes=32 << 20),
        "profiles",
    )
    check(
        control["independent"] == current["independent"] and control["biff"]["books"] == current["biff"]["books"],
        "physical book inventory",
    )
    for x, y in zip(control["rows"], current["rows"], strict=True):
        check((x["code"], x["sha"]) == (y["code"], y["sha"]), "source")
        if x["format"] == "zip":
            check(x["archive"] == y["archive"], "ZIP origin changed")
            entries = y["archive"]["entries"]
            check(
                all(e.get("delivery") == "origin_denied" for e in entries if e["state"] in ("read", "duplicate")),
                "direct child delivery",
            )
            if y["archive"]["state"] == "missing_directory":
                check(not entries, "truncated ZIP")
            elif any(e["state"] == "crc_mismatch" for e in entries):
                check(any(e["state"] == "read" for e in entries), "ZIP sibling")
        expected = scores(x["stats"])
        status = x["result"]
        if x["format"] == "gsfx":
            count = 7 if x["code"].endswith("001") else 3
            expected.update(
                accepted=1, sealed=1, refused=0, empty=0, parts=count, gaps=count, unknown=0, original_bytes=x["bytes"]
            )
            status = "accepted"
        if x["format"] == "pdf" and x["result"] == "Limit" and y["result"] == "unsupported":
            status = "unsupported"
        if x["format"] == "xlsx" and y["stats"].get("gaps") == 4 and y["stats"].get("read") == 3:
            expected.update(gaps=4, read=3)
        check(scores(y["stats"]) == expected and y["result"] == status, "unexplained change " + x["code"])
    return current


def main(args):
    index, files = scan(ARCHIVE, True)
    base = prepare()
    control = native(args.control, args.current)
    manifest, old = batch.read_run(args.old)
    check(manifest["client"] == load(args.control)["images"][0], "control build")
    with (ROOT / "benchmarks/baseline/corpus-files.csv").open() as stream:
        published = list(csv.DictReader(stream))
    a, first = batch.read_run(args.first)
    b, second = batch.read_run(args.second)
    check(a == b and a["client"] == control["images"][0] and len(old) == 71, "installation or inventory")
    totals: Counter[str] = Counter()
    results = []
    for doc, x, y, z, run, past in zip(documents(index), old, first, second, control["rows"], published, strict=True):
        check(
            (past["code"], past["client"], int(past["items"])) == (x["code"], x["state"], x.get("items", 0))
            and int(past["fields"] or 0) == run["stats"]["estimate_fields"],
            "control export",
        )
        for row in (x, y, z):
            check(
                all(row[k] == doc[k] for k in ("sha", "code", "bytes"))
                and row["id"] == x["id"]
                and row["analysis"] == "disabled",
                "input",
            )
        check(
            not y["replay"]
            and z == dict(y, seconds=z["seconds"], replay=bool(y["receipt"]))
            and y["state"] != "unavailable",
            "replay",
        )
        check(run["sha"] == doc["sha"] and run["stats"]["sealed"] == int(bool(y["receipt"])), "native")
        if not y["receipt"] and not (
            doc["format"] == "pdf" and y["reason"] == "unsupported" and run["result"] == "Limit"
        ):
            check(y["reason"] == run["result"], "native refusal")
        if x["receipt"]:
            addresses(args.old, x)
        if y["receipt"]:
            addresses(args.first, y)
            check(
                [[p[k] for k in ("id", "state", "reason", "blocks")] for p in y["parts"]] == run["snapshot"]["parts"],
                "native inventory",
            )
            check(digest(args.second / z["details"]) == y["pages_sha256"], "replayed pages")
        stats = compare(args.old, args.first, x, y, base / doc["file"], files, control)
        if "fields" in stats:
            check(stats["fields"] == run["stats"]["estimate_fields"], "field count")
        totals.update(stats)
        results.append(
            dict(
                code=y["code"],
                before=x["reason"] or x["state"],
                after=y["reason"] or y["state"],
                stage=y["stage"],
                native=run["result"],
                pages=y.get("pages", 0),
                estimate_fields=past["fields"],
                subject=past["subject"],
                gaps=" ".join(p["id"] + "=" + p["reason"] for p in y["parts"] if p["reason"]),
                old_items=x.get("items", 0),
                items=y.get("items", 0),
                **y["counts"],
                first_s=y["seconds"],
                repeat_s=z["seconds"],
                **stats,
            )
        )
    check(
        [totals[k] for k in ("retained", "cells", "landmarks", "biff", "blank", "positions", "fields")]
        == [34947, 589803, 796, 64394, 61229, 510, 2518],
        "regression",
    )
    check(totals["refs"] == 41, "BIFF coverage")
    check(totals["nodes"] == 98 and totals["projected"] == 24 and totals["refs"] == 41, "layer or reference loss")
    check(all(totals[k] == 510 for k in ("numbers", "names", "units")) and totals["headers"] == 19, "host diagnostic")
    out = ROOT / "target/reports/readers"
    out.mkdir(parents=True, exist_ok=True)
    with (out / "files.csv").open("w") as stream:
        writer = csv.DictWriter(
            stream, fieldnames=list(dict.fromkeys(k for r in results for k in r)), lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(results)
    print("PASS", a["client"], totals)


def public(
    old_csv=ROOT / "benchmarks/baseline/corpus-files.csv",
    new_csv=ROOT / "target/reports/readers/files.csv",
):
    """Check the published counters without any private run or document."""
    with Path(old_csv).open() as stream:
        old = list(csv.DictReader(stream))
    with Path(new_csv).open() as stream:
        rows = list(csv.DictReader(stream))
    counters: Counter[str] = Counter()
    for before, row in zip(old, rows, strict=True):
        check(
            (row["code"], row["old_items"], row["estimate_fields"], row["subject"])
            == (before["code"], before["items"], before["fields"], before["subject"]),
            "baseline",
        )
        check(
            row["before"] == (before["client"] if before["client"] != "refused" else before["reasons"]), "prior status"
        )
        check(row["after"] == (row["before"] if before["declared"] != "gsfx" else "partial"), "batch status")
        check((row["pages"] != "0") == (row["native"] == "accepted"), "receipt")
        for key in (
            "pages",
            "items",
            "stored",
            "gap",
            "empty",
            "retained",
            "cells",
            "landmarks",
            "biff",
            "blank",
            "nodes",
            "positions",
            "refs",
            "projected",
            "numbers",
            "names",
            "units",
            "headers",
            "estimate_fields",
        ):
            counters[key] += int(row[key] or 0)
    check(
        len(rows) == 71
        and counters
        == Counter(
            pages=4803,
            items=35555,
            stored=101,
            gap=63,
            empty=6,
            retained=34947,
            cells=589803,
            landmarks=796,
            biff=64394,
            blank=61229,
            nodes=98,
            positions=510,
            refs=41,
            projected=24,
            numbers=510,
            names=510,
            units=510,
            headers=19,
            estimate_fields=5647,
        ),
        "published totals",
    )
    print("PASS 71 inputs, 34947 retained records, 510 positions, 98 XML nodes, 41 BIFF references")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        public()
        sys.exit(0)
    parser = argparse.ArgumentParser()
    for name in ("control", "current", "old", "first", "second"):
        parser.add_argument(name, type=Path)
    main(parser.parse_args())
