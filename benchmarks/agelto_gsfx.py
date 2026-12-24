"""Read-only comparison of GSFX exports against authenticated inputs. No publication."""
from collections import Counter
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET
import zipfile

from benchmarks import batch, readers
from benchmarks.corpus import ARCHIVE, ROOT, VERSION, check, documents, scan, unpack


def children(parent, path):
    seen = Counter()
    for node in parent:
        seen[node.tag] += 1
        yield node, f"{path}/{node.tag}[{seen[node.tag]}]"


def positions(root):
    # Agelto f732da075 GsfxXmlParser::parseChapter, parsePosition, readQuantityResult.
    # Preserve both lexemes, including empty Result. Never evaluate an expression.
    def walk(parent, path):
        for node, here in children(parent, path):
            if node.tag in ("Chapter", "Chapters"):
                yield from walk(node, here)
            elif parent.tag == "Chapter" and node.tag == "Position":
                quantities = []
                for child, sub in children(node, here):
                    if child.tag == "Quantity":
                        quantities.append(dict(path=sub, attributes=child.attrib))
                yield here, node.attrib, parent.attrib, quantities

    yield from walk(root, "/Document[1]")


def quantity(path, attrs, quantities):
    selected = (path, "Quantity", attrs["Quantity"]) if "Quantity" in attrs else None
    for i, entry in enumerate(quantities, 1):
        check(entry["path"] == f"{path}/Quantity[{i}]", "foreign quantity")
        if "Result" in entry["attributes"]:
            selected = entry["path"], "Result", entry["attributes"]["Result"]
    return selected


def decimal(value):
    if value is None or not re.fullmatch(r"[+-]?[0-9]+(?:[.,][0-9]+)?", str(value).strip()):
        return None
    return Decimal(str(value).strip().replace(",", "."))


def compare(source, records, files, code, legacy, outcomes=None):
    with zipfile.ZipFile(BytesIO(source)) as archive:
        member = archive.infolist()[1]
        check(member.filename == "Data.xml" and member.file_size <= 4 << 20, "member")
        xml = archive.read(member)
    root = ET.fromstring(xml)
    check(root.tag == "Document", "root")
    # Independent address replay against a second tree. Only this diagnostic owns XML.
    replay = ET.fromstring(xml)

    def verify(path, attr, value):
        target = replay.find("." + path.removeprefix("/Document[1]"))
        check(target is not None and target.attrib.get(attr) == value, "address")

    result = Counter()
    headers = {}
    observed = {}
    for (part, row), (path, attrs, chapter, children_xml) in zip(records, positions(root), strict=True):
        check(part == "part2" and row["member"] == 1 and row["tag"] == "Position"
              and row["path"] == path and row["attributes"] == attrs, "D18/XML disagreement")
        if legacy:
            check("quantities" not in row and "chapter_attributes" not in row, "not a legacy export")
            quantities = children_xml
        else:
            check(row["chapter_attributes"] == chapter and row["quantities"] == children_xml,
                  "D18/XML nested fields")
            chapter, quantities = row["chapter_attributes"], row["quantities"]
        parent = path.rsplit("/", 1)[0]
        verify(parent, "Caption", chapter["Caption"])
        headers[parent] = chapter["Caption"]
        number = row["attributes"]["Number"]
        check(number and number not in observed, "ambiguous position")
        for field in ("Number", "Caption", "Units", "Quantity"):
            if field in attrs:
                verify(path, field, row["attributes"][field])
        chosen = quantity(row["path"], row["attributes"], quantities)
        if chosen:
            verify(*chosen)
        observed[number] = row["attributes"], chosen[2] if chosen else None
        result["positions"] += 1
    for tag, query in {"resources": ".//Position/Resources/*", "coefficients": ".//Position/Koefficients/K",
                       "price_nodes": ".//Position/PriceCurr", "indexes": "./Indexes/*/Index"}.items():
        result[tag] = len(root.findall(query))

    # Labels enter only after extraction. Join by number alone, headers by ordinal.
    fixtures = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
    gold = next(x["gold_path"] for x in fixtures if x["code"] == code)
    labels = json.loads(files["evaluator/" + gold.removeprefix("resources/corpus/")], parse_float=Decimal)
    captions = iter(headers.values())
    def record(label, values):
        if outcomes is not None:
            for field in batch.FIELDS:
                if label.get(field) not in (None, ""):
                    outcomes.append("missing" if field not in values else "value" if values[field] else "wrong")

    for estimate in labels["estimates"]:
        for label in estimate["rows"]:
            result["targets"] += sum(label.get(k) not in (None, "") for k in batch.FIELDS)
            if label["row_type"] == "section_header":
                same = next(captions) == label["name"]
                result["header_matches"] += same
                record(label, {} if legacy else dict(name=same))
                continue
            check(label["row_type"] == "item", "row type")
            attrs, resolved = observed.pop(str(label["source_position_number"]))
            result["prior_matches"] += 1 + (attrs.get("Caption") == label["name"]) + (
                attrs.get("Units") == label["unit"])
            values = dict(source_position_number=True, name=attrs.get("Caption") == label["name"],
                          unit=attrs.get("Units") == label["unit"])
            expected = label["quantity"]
            if expected is not None:
                check(decimal(expected) is not None, "nondecimal target")
                result["quantity_targets"] += 1
                result["attribute_matches"] += decimal(attrs.get("Quantity")) == decimal(expected)
                result["quantity_matches"] += decimal(resolved) == decimal(expected)
                if not legacy and resolved is not None:
                    values["quantity"] = decimal(resolved) == decimal(expected)
            else:
                result["extra_quantities"] += resolved is not None
            record(label, values)
    check(not observed and next(captions, None) is None, "extra position or header")
    result["unmatched"] = result["targets"] - sum(result[k] for k in (
        "prior_matches", "header_matches", "quantity_matches"))
    return result


def measure(folder, legacy=False, progress=False):
    index, files = scan(ARCHIVE, True)
    manifest, rows = batch.read_run(folder)
    check(not legacy or manifest["client"] == json.loads((ROOT/"reports/17/regression.json").read_bytes())["images"][0],
          "client")
    totals, results = Counter(), {}
    observations = []
    sources = {doc["sha"]: doc for doc in documents(index)}
    for row in rows:
        doc = sources[row["sha"]]
        check(doc["bytes"] == row["bytes"] and row.get("code", doc["code"]) == doc["code"], "source")
        if doc["format"] == "gsfx":
            check(row["details"] == row["id"] + ".jsonl" and re.fullmatch("[0-9a-f]{64}", row["id"]), "path")
            readers.addresses(folder, row)
            raw = unpack(files["inputs/" + doc["path"]])
            check(doc["code"] not in results, "duplicate document")
            outcomes = []
            counts = compare(raw, batch.pages(folder, row), files, doc["code"], legacy, outcomes)
            check(len(outcomes) == counts["targets"], "outcomes")
            observations.append(dict(code=doc["code"], positions=counts["positions"], targets=outcomes,
                                     accepted=bool(row["receipt"]), complete=row["state"] == "stored",
                                     external_calls=0, false_confirmations=0))
            results[doc["code"]] = counts
            totals.update(counts)
    check(len(results) == 2, "GSFX set")
    if progress:
        return dict(run="gsfx17" if legacy else "gsfx18", scope="probe", modes=dict(code=observations))
    mode = "stage17-export-plus-xml" if legacy else "D18-checked-against-xml"
    return dict(corpus=VERSION, mode=mode, client=manifest["client"], confirmed=0,
                documents=results, totals=totals)


if __name__ == "__main__":
    progress = "--progress" in sys.argv
    print(json.dumps(measure(Path(sys.argv[1]), "--legacy" in sys.argv, progress),
                     indent=None if progress else 2, sort_keys=True))
