"""Reconcile GSFX D18 observations with a second XML parser and known labels.

The shadow adapter never sees originals or labels. Only aggregate counters leave
the evaluator. The archived and native mappings are separate, fixed profiles.
"""
from collections import Counter
from decimal import Decimal
from fractions import Fraction
from io import BytesIO
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET
import zipfile

from integrations.agelto.shadow import METHOD, compare
from benchmarks import batch
from integrations.agelto.gsfx import children, decimal, positions
from benchmarks.corpus import ARCHIVE, VERSION, check, documents, scan, unpack


def contents(node, path, tags=()):
    for child, here in children(node, path):
        keys = tags + (child.tag,)
        yield keys, dict(path=here, attributes=child.attrib)
        yield from contents(child, here, keys)


def verify_saved(position, observation, counts):
    """Independent arithmetic using rational numbers and XML in source order."""
    def value(text):
        return Fraction(text.replace(",", "."))

    totals = {}
    for node in position.findall("Itog/ItogRes/Itog/Itog"):
        key = node.get("DataType")
        if "TotalCurr" in node.attrib and key != "Res":
            check(key not in totals, "duplicate total")
            totals[key] = value(node.get("TotalCurr"))
    saved = observation.fields.get("TotalWithNP")
    if not totals:
        check(saved is None, "invented saved total")
        return
    check(saved is not None and Fraction(saved.value) == totals["TotalWithNP"], "saved total")
    counts["saved_total"] += 1
    if "TotalPos" in totals:
        direct_cost = sum(totals.get(k, 0) for k in ("OT", "OTM", "EM", "MAT"))
        ok = direct_cost == totals["TotalPos"] and direct_cost + totals["Nacl"] + totals["Plan"] == saved.value
        check(ok == (observation.checks["components"] and observation.checks["overheads"]), "component check")
        counts["saved_components_checked"] += ok
    else:
        rates = position.find("PriceCurr").attrib
        check(set(rates) in ({"MT"}, {"EM"}), "unexpected unit rate")
        amount = value(position.find("Quantity").get("Result")) * value(next(iter(rates.values())))
        scaled = int(abs(amount) * 100 + Fraction(1, 2)) * (-1 if amount < 0 else 1)
        ok = Fraction(scaled, 100) == saved.value
        check(ok == observation.checks["extended"], "extension check")
        counts["saved_extension_checked"] += ok


def audit(source, items, observations):
    with zipfile.ZipFile(BytesIO(source)) as archive:
        member = archive.infolist()[1]
        check(member.filename == "Data.xml" and member.file_size <= 4 << 20, "member")
        root = ET.fromstring(archive.read(member))
    counts = Counter()
    catalog = [node for keys, node in contents(root, "/Document[1]") if keys in (
        ("Indexes", "IndexesPos", "Index"), ("Indexes", "IndexesRes", "Index"), ("Koefficients", "K"))]
    check(items[0]["value"]["catalog_v1"] == catalog, "catalog mismatch")
    indices = {}
    for kind in ("Pos", "Res"):
        codes = Counter(t.get("Code") for t in root.findall(f"./Indexes/Indexes{kind}/Index"))
        counts["index_nodes"] += codes.total()
        indices[kind] = codes

    paths = list(positions(root))
    xml_rows = root.findall("./Chapters/Chapter/Position")
    for item, obs, direct, position in zip(items, observations, paths, xml_rows, strict=True):
        row = item["value"]
        path, attrs, chapter, quantities = direct
        check(path == obs.path and obs.member == 1 and position.attrib == attrs == row["attributes"]
              and chapter == row["chapter_attributes"] and quantities == row["quantities"], "position mismatch")
        check(row["row"] == counts["positions"]+1 and ("catalog_v1" in row) == (row["row"] == 1), "record order")
        children_xml = []
        sources = {path: attrs, path.rsplit("/", 1)[0]: chapter}
        sources.update({t["path"]: t["attributes"] for t in quantities})
        for keys, node in contents(position, path):
            if (keys in (("PriceBase",), ("PriceCurr",), ("Total",), ("ExcludedKfs",),
                         ("Koefficients", "K"), ("Itog", "ItogRes", "Itog", "Itog")) or
                    (keys[0] == "Resources" and len(keys) >= 2)):
                children_xml.append(node)
                sources[node["path"]] = node["attributes"]
        check(children_xml == row["nodes_v1"], "price path, ordering or attributes")
        counts["nested_nodes"] += len(children_xml)
        for field in obs.fields.values():
            check(field.sources and all(k in sources[p] for p, k in field.sources), "unresolved field")
        resources = position.findall("Resources/*")
        counts["resource_nodes"] += len(resources)
        counts["operator_details"] += len(position.findall("Resources/Mch/Tzm2022"))
        counts["omitted_resources"] += len(obs.omitted_resources)
        counts["position_coefficients"] += len(position.findall("Koefficients/K"))
        for kind, nodes in (("Pos", [position]), ("Res", resources)):
            for node in nodes:
                if node.get("IndexCode"):
                    count = indices[kind][node.get("IndexCode")]
                    suffix = "resolved" if count == 1 else "ambiguous" if count else "missing"
                    counts[kind.lower()+"_index_"+suffix] += 1
        counts["positions"] += 1
        counts[obs.profile] += 1
        counts["rounding_conflicts"] += obs.checks.get("same_rounding") is False
        counts["semantic_conflicts"] += obs.checks.get("same_as_legacy") is False
        verify_saved(position, obs, counts)
    return counts


def score(observations, files, code, totals):
    fixtures = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
    gold = next(x["gold_path"] for x in fixtures if x["code"] == code)
    labels = json.loads(files["evaluator/"+gold.removeprefix("resources/corpus/")], parse_float=Decimal)
    # Join by physical order, including headers. Never search for a matching value or position number.
    rows = []
    previous = None
    for obs in observations:
        parent = obs.path.rsplit("/", 1)[0]
        if parent != previous:
            rows.append(("section_header", {"name": obs.fields["header"]}))
            previous = parent
        rows.append(("item", obs.fields))
    outcomes = {"legacy": [], "native": []}
    expected = [r for es in labels["estimates"] for r in es["rows"]]
    for i, ((kind, fields), target) in enumerate(zip(rows, expected, strict=True), 1):
        check(i == target["row_index"] and kind == target["row_type"], "row order")
        for field in batch.FIELDS:
            truth = target.get(field)
            if truth in (None, ""):
                if field == "total_price_curr":
                    totals["extra_amounts"] += "legacy" in fields or "native" in fields
                continue
            totals["targets"] += 1
            if field in ("quantity", "total_price_curr", "unit_price_curr"):
                truth = decimal(truth)
                check(truth is not None, "expected decimal")
            for mode, states in outcomes.items():
                key = mode if field == "total_price_curr" else field
                state = "missing" if key not in fields else "value" if fields[key].value == truth else "wrong"
                states.append(state)
                totals[mode+"_"+state] += 1
                if field == "total_price_curr":
                    totals[mode+"_amount_"+state] += 1
    return outcomes


def measure(folder):
    index, files = scan(ARCHIVE, True)
    manifest, rows = batch.read_run(folder)
    totals, results = Counter(), {}
    series = {"legacy": [], "native": []}
    sources = {doc["sha"]: doc for doc in documents(index) if doc["format"] == "gsfx"}
    for row in rows:
        if row["sha"] not in sources:
            continue
        doc = sources[row["sha"]]
        code = doc["code"]
        check(code not in results and doc["bytes"] == row["bytes"] and row["state"] == "partial"
              and row["details"] == row["id"]+".jsonl" and re.fullmatch("[0-9a-f]{64}", row["id"]), "source")
        records = list(batch.pages(folder, row))
        with (folder / row["details"]).open("rb") as stream:
            items = [item for line in stream for item in json.loads(line)["items"]]
        check(records == [(item["address"]["part"], item["value"]) for item in items], "replay")
        observations = [compare(item) for item in items]
        counts = audit(unpack(files["inputs/"+doc["path"]]), items, observations)
        outcomes = score(observations, files, code, counts)
        for mode, states in outcomes.items():
            series[mode].append(dict(code=code, positions=counts["positions"], accepted=True, complete=False,
                                     targets=states, external_calls=0, false_confirmations=0))
        results[code] = counts
        totals.update(counts)
    check(len(results) == 2, "GSFX set")
    summary = dict(corpus=VERSION, client=manifest["client"], method=METHOD,
                   confirmed=0, documents=results, totals=totals)
    return summary, {m: dict(run="gsfx18_"+m, scope="probe", modes=dict(code=rows)) for m, rows in series.items()}


if __name__ == "__main__":
    summary, series = measure(Path(sys.argv[1]))
    if len(sys.argv) > 2:
        print(json.dumps(series[sys.argv[2]], sort_keys=True))
    else:
        print(json.dumps(summary, indent=2, sort_keys=True))
