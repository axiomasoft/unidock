"""Evaluator only. Independent physical inventory and XML pass over already prepared inputs."""

import json
import posixpath
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from itertools import groupby, zip_longest
from pathlib import Path
from typing import TypedDict

from benchmarks.corpus import check, documents, sha

MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


class _Location(TypedDict, total=False):
    """Locations include package members and non-workbook parts."""

    kind: str
    package: list[dict[str, str | int]]
    style_xml: str
    part: str
    path: str
    id: str
    name: str
    visibility: str
    sheetId: int


def flag(attr):
    return attr in ("true", "1")


def coord(a):
    x = 0
    for i, c in enumerate(a):
        if c.isdigit():
            return x, int(a[i:])
        x = x * 26 + ord(c) - 64
    raise ValueError("coordinate")


def string(node):
    return "".join(
        x.text or "" for x in node.iter(MAIN + "t") if not any(x in phon for phon in node.findall(MAIN + "rPh"))
    )


def rows(z, locator, sst, observed, counts):
    raw = z.read(locator["path"])
    sheet = ET.fromstring(raw)  # noqa: S314  # local corpus fixture XML
    hidden: set[int] = set()
    for col in sheet.findall(f"{MAIN}cols/{MAIN}col"):
        cols = range(int(col.attrib["min"]), int(col.attrib["max"]) + 1)
        (hidden.update if flag(col.get("hidden")) else hidden.difference_update)(cols)
    spans = [m.attrib["ref"] for m in sheet.findall(f"{MAIN}mergeCells/{MAIN}mergeCell")]
    counts["merges"] += len(spans)
    counts["hidden_columns"] += len(hidden)
    source = sheet.findall(f"{MAIN}sheetData/{MAIN}row")
    for i, (row, block) in enumerate(zip_longest(source, observed)):
        check(row is not None and block is not None, "row coverage")
        r = int(row.attrib["r"])
        if i == 0:
            check(sorted(spans) == sorted(block["merge_spans"]), "merge spans")
        check(block["row"] == r and block["hidden"] == flag(row.get("hidden")), "hidden row")
        counts["rows"] += 1
        counts["hidden_rows"] += block["hidden"]
        cells = row.findall(MAIN + "c")
        check(len(cells) == len(block["cells"]), "cell count")
        for c in cells:
            ref = c.attrib["r"]
            x, y = coord(ref)
            cell = block["cells"][ref]
            start, end = block["ranges"][ref]
            check(y == r and cell["cell"] == ref and raw[start:end] == block["raw"][ref].encode(), "source range")
            check(
                cell["visibility"] == dict(row=block["hidden"], col=x in hidden, sheet=locator["visibility"]),
                "visibility",
            )
            check(cell["style"] == (int(c.attrib["s"]) if "s" in c.attrib else None), "style")
            counts["styled"] += cell["style"] is not None
            f = c.find(MAIN + "f")
            counts["formulas"] += f is not None
            check(cell["formula"] == (None if f is None else dict(attributes=f.attrib, source=f.text or "")), "formula")
            t = c.get("t", "n")
            v = c.find(MAIN + "v")
            value = None if v is None else v.text or ""
            if t == "inlineStr" and c.find(".//" + MAIN + "t") is not None:
                value = string(c)
            if t == "s":
                if value is None:
                    raise ValueError("missing shared string index")
                index = int(value)
                check(0 <= index < len(sst), "invalid shared string index")
                check(
                    sst[index] == block["strings"][ref] and cell["sst_index"] == index,
                    f"shared string {locator['part']} {ref} {index}",
                )
                counts["sst_refs"] += 1
            state = (
                "absent"
                if value is None
                else (
                    ("empty_string" if t in ("str", "inlineStr") else "empty")
                    if value == ""
                    else ("error" if t == "e" else "present")
                )
            )
            counts[state] += 1
            check(
                t == cell["type"]
                and cell["cache"]["state"] == state
                and cell["cache"].get("lexeme") == (value or None),
                "lexeme",
            )
            counts["cells"] += 1


def packets(stream):
    for line in stream:
        key, part, packet = json.loads(line)
        yield key, part, packet


def verify(run, index):
    locations: dict[str, list[_Location]] = {}
    for line in (run / "locations").read_bytes().splitlines():
        key, loc = json.loads(line)
        locations.setdefault(key, []).append(loc)
    sources = {r["sha"]: r for r in documents(index) if r["format"] == "xlsx"}
    result = {}
    with (run / "observations").open("rb") as stream:
        for key, items in groupby(packets(stream), lambda item: item[0]):
            if key not in sources:
                continue
            row = sources[key]
            p = Path("/inputs") / row["file"]
            check(sha(p.read_bytes()) == key, "independent input")
            loc = locations[key]
            count: Counter[str] = Counter()
            with zipfile.ZipFile(p) as z:
                physical = sorted(loc[0]["package"], key=lambda item: item["index"])
                for member, evidence in zip(z.infolist(), physical, strict=True):
                    check(
                        (
                            member.filename,
                            member.file_size,
                            member.CRC,
                            member.header_offset,
                            member.compress_size,
                            sha(z.read(member)),
                        )
                        == tuple(evidence[k] for k in ("name", "bytes", "crc", "offset", "packed", "sha")),
                        "ZIP directory",
                    )
                    count["members"] += 1
                rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))  # noqa: S314  # local corpus fixture XML
                targets = {r.attrib["Id"]: posixpath.join("xl", r.attrib["Target"]).lstrip("/") for r in rels}
                book = ET.fromstring(z.read("xl/workbook.xml"))  # noqa: S314  # local corpus fixture XML
                sheets = book.findall(f"{MAIN}sheets/{MAIN}sheet")
                actual = [s for s in loc if s["kind"] == "worksheet"]
                sst = []
                for rel in rels:
                    kind = rel.attrib["Type"].split("/")[-1]
                    if kind == "styles":
                        check(z.read(targets[rel.attrib["Id"]]) == loc[0]["style_xml"].encode(), "style table")
                    if kind == "sharedStrings":
                        sst = [string(i) for i in ET.fromstring(z.read(targets[rel.attrib["Id"]]))]  # noqa: S314
                by_part = {}
                for s, got in zip(sheets, actual, strict=True):
                    rid = s.attrib[REL + "id"]
                    check(
                        (targets[rid], rid, s.get("name"), s.get("state", "visible"), int(s.attrib["sheetId"]))
                        == tuple(got[k] for k in ("path", "id", "name", "visibility", "sheetId")),
                        "sheet",
                    )
                    by_part[got["part"]] = got
                    count["sheets"] += 1
                for part, blocks in groupby(items, lambda item: item[1]):
                    if part in by_part:
                        rows(
                            z,
                            by_part.pop(part),
                            sst,
                            (rec for _, _, b in blocks for rec in b.get("records", [b])),
                            count,
                        )
                for empty in by_part.values():
                    rows(z, empty, sst, [], count)
            result[row["code"]] = count
    check(len(result) == len(sources), "missing workbook")
    print("independent", len(result), sum(result.values(), Counter()))
    return result
