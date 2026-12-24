"""Score a fixed regression subset. Only this evaluator sees labels and visual control boxes."""

from collections import Counter, defaultdict
from decimal import Decimal
import json
from pathlib import Path
import re
import sys

from jsonschema import Draft202012Validator

from adapters.host.tables import Table, decimal
from benchmarks import batch
from benchmarks.corpus import ARCHIVE, check, documents, scan, sha
from benchmarks.scan18 import SCAN
from examples.estimates import extract, percent_check
from tools.progress import report

SCHEMA = Draft202012Validator(
    json.loads((Path(__file__).resolve().parents[1] / "adapters/ocr/observation-v1.json").read_bytes())
)
SSR = "EST-PDF-SSR-003"
MODES = {
    "ocr": ("ocr",),
    "prepared": ("prepared",),
    "combined": ("prepared", "ocr"),
    "retry": ("prepared", "ocr", "local6", "local7"),
}
# Original-page visual references. These never enter the projector. Indices in FIELDS order.
# SCAN upright at 1710x1209, SSR at 1500x1200. Top left, half-open.
CONTROLS = {
    SCAN: [
        (0, "section1", 2, (105, 244, 410, 271)),
        (3, "section2", 3, (110, 981, 400, 1010)),
        (11, "tax", 13, (300, 607, 419, 635)),
    ],
    SSR: [
        (0, "chapter", 1, (88, 665, 425, 686)),
        (1, "position1", 1, (88, 686, 133, 777)),
        (2, "name1", 1, (307, 686, 690, 777)),
        (3, "amount1", 1, (1262, 686, 1397, 777)),
        (4, "position2", 1, (88, 826, 133, 888)),
        (5, "name2", 1, (307, 826, 690, 888)),
        (6, "amount2", 1, (1262, 826, 1397, 888)),
    ],
}


def correct(role, text, expected):
    value = " ".join(text.split())
    if role.startswith("amount"):
        return decimal(value) == Decimal(expected)
    if role.startswith("section"):
        value = re.sub(r"^(Раздел [0-9]+): ", r"\1. ", value)
    if role == "tax":
        value = re.sub(r"^НДС \(([0-9]+%)\)$", r"НДС \1", value)
    return value == expected


def inside(code, n, reading, page, box):
    if n != page:
        return False
    l, t, r, b = box
    for word in reading.words:
        points = word["value"]["observation"]["pdf_mpt"]
        x, y = (sum(coords) / 4000 for coords in zip(*points, strict=True))
        u, v = ((841 - y) * 1710 / 841, (595 - x) * 1209 / 595) if code == SCAN else (x, 1200 - y)
        if not (l <= u < r and t <= v < b):
            return False
    return bool(reading.words)


def score(code, gold, predictions):
    states = ["missing"] * len(gold)
    counts = Counter(address_correct=0, address_wrong=0, conflicts=0)
    pairs = []
    for index, role, page, box in CONTROLS.get(code, ()):
        if role not in predictions:
            continue
        n, reading = predictions[role]
        address = inside(code, n, reading, page, box)
        value = correct(role, reading.text, gold[index])
        states[index] = ("pair" if address else "value") if value else "wrong"
        counts["address_correct"] += address
        counts["address_wrong"] += not address
        counts["conflicts"] += reading.conflict
        if address and value:
            pairs.append(
                dict(
                    target=index,
                    page=n,
                    ref=reading.address["ref"],
                    role=role,
                    literal=reading.text == gold[index],
                    conflict=reading.conflict,
                )
            )
    return states, counts, pairs


def pages(folder, row, method):
    records = list(batch.pages(folder, row))
    with (folder / row["details"]).open("rb") as stream:
        items = [i for line in stream for i in json.loads(line)["items"]]
    groups = defaultdict(list)
    structure = {}
    counts = Counter()
    for (part, v), item in zip(records, items, strict=True):
        n = v["page"]
        if part == f"part{n}":
            structure[n] = v
            continue
        check(part == f"ocr{n}" and v["method"] == method and v["source_sha"] == row["sha"], "layer")
        check(SCHEMA.is_valid(v), "observation schema")
        obs = v["observation"]
        if obs["kind"] == "region":
            check(
                obs["object"] == structure[n]["object"] and obs["rotate"] == structure[n]["rotate"],
                "identity",
            )
            counts.update({"gap_" + k: 1 for k in obs["gaps"]})
        if obs["kind"] == "word":
            counts[obs["profile"] + "_words"] += 1
        counts[obs["kind"]] += 1
        if obs["kind"] == "cell":
            counts["retry_cells"] += bool(obs.get("attempts"))
            counts["cell_conflicts"] += obs["conflict"]
            for attempt in obs.get("attempts", {}).values():
                counts["attempt_" + attempt["status"]] += 1
        if obs["kind"] == "word":
            profile = groups[n][0]["value"]["observation"]["profiles"][obs["profile"]]
            if "inverse" in profile:
                a, b, c, d, e, f = map(float, profile["inverse"])
                for (u, y), (px, py) in zip(obs["px"], obs["pdf_mpt"], strict=True):
                    check(
                        abs(a * u + c * y + e - px / 1000) < 0.00051
                        and abs(b * u + d * y + f - py / 1000) < 0.00051,
                        "geometry",
                    )
        groups[n].append(item)
    check(groups.keys() == structure.keys() and counts["region"] == len(groups), "missing page")
    tables = {n: Table(items) for n, items in groups.items()}
    for n, table in tables.items():
        local = set()
        for item in table.cells.values():
            obs = item["value"]["observation"]
            for mode, attempt in obs.get("attempts", {}).items():
                if attempt["status"] != "read":
                    check(mode not in obs["readings"], "failed retry")
                    continue
                a, b, c, d, e, f = map(float, attempt["crop_to_deskew"])
                g, h, i, j, k, l = map(float, table.layout["inverse"])
                for word in obs["readings"][mode]["words"]:
                    w = table.items[word]["value"]["observation"]
                    check(word not in local and w["profile"] == mode, "local identity")
                    local.add(word)
                    for (u, y), (px, py) in zip(w["px"], w["pdf_mpt"], strict=True):
                        x, z = a * u + c * y + e, b * u + d * y + f
                        check(
                            abs(g * x + i * z + k - px / 1000) < 0.00051
                            and abs(h * x + j * z + l - py / 1000) < 0.00051,
                            "crop geometry",
                        )
        check(
            local
            == {
                r
                for r, it in table.items.items()
                if it["value"]["observation"].get("profile") in ("local6", "local7")
            },
            "local coverage",
        )
    return tables, counts


def junction(tables, visual, source):
    """Additional provisional controls sealed from the source image before reading OCR."""
    raw = visual.read_bytes()
    check(sha(raw) == "852f9bb779221005665ab4e98d52a3b248ed6ecd63bf492ba316f6aae9009f52", "visual version")
    data = json.loads(raw)
    check(data["source"] == source and data["canvas"] == [1710, 1209], "visual source")
    totals = {}
    for mode, profiles in MODES.items():
        counts = Counter()
        for region in data["regions"]:
            n, role = region["page"], region["role"]
            if n not in (3, 4) or role == "section":
                continue
            table = tables[n]
            # Count full line items from the bottom. The first band of p3 is carried over.
            ordinal = {4: -1, 5: -2, 6: -1}[region["position"]]
            first, end = table.layout["row_groups"][ordinal]["rows"]
            column = dict(position=0, unit=3, volume=4, empty=5, volume_total=6, base=9, current=11)[role]
            if column == 5 and region["rect"][0] > 1400:
                column = 11
            key = end - 1 if role in ("base", "current") else first
            reading = dict(table.project(profiles)).get((key, column))
            if role == "empty":
                counts["negatives"] += 1
                counts["negative_proposals"] += reading is not None
                continue
            counts["positive"] += 1
            if reading is None:
                counts["missing"] += 1
                continue
            value = reading.text == region["text"]
            address = inside(SCAN, n, reading, n, region["rect"])
            counts["value"] += value
            counts["address"] += address
            counts["pair"] += value and address
            counts["conflicts"] += reading.conflict
            counts[role + "_pair"] += value and address
        totals[mode] = counts
    return totals


def evaluate(folder, visual=None):
    index, files = scan(ARCHIVE, True)
    source = {doc["sha"]: doc["code"] for doc in documents(index) if doc["format"] == "pdf"}
    fixtures = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
    paths = {f["code"]: f["gold_path"] for f in fixtures}
    method = sha(Path("adapters/ocr/method.lock").read_bytes())
    manifest, rows = batch.read_run(folder)
    results = {m: [] for m in MODES}
    evidence = {}
    for row in rows:
        code = source.pop(row["sha"])
        check(
            row["state"] == "partial"
            and all(p["reason"] in ("ocr_unverified", "pdf_structure_only") for p in row["parts"]),
            "trial state",
        )
        tables, counts = pages(folder, row, method)
        predictions = {m: extract(tables, profiles) for m, profiles in MODES.items()}
        gold = []
        if paths.get(code):
            labels = json.loads(files["evaluator/" + paths[code].removeprefix("resources/corpus/")])
            gold = [
                str(r[k])
                for e in labels["estimates"]
                for r in e["rows"]
                for k in batch.FIELDS
                if r.get(k) not in ("", None)
            ]
        entry = evidence[code] = dict(
            records=counts,
            controls=len(CONTROLS.get(code, ())),
            proposals={mode:len(found) for mode,found in predictions.items()},
            seconds=row["seconds"],
            disk_bytes=(folder / row["details"]).stat().st_size,
        )
        if code == SCAN and visual is not None:
            entry["junction"] = junction(tables, visual, row["sha"])
        for mode, selected in predictions.items():
            states, audit, pairs = score(code, gold, selected)
            entry[mode] = pairs
            if code == SSR:
                entry.setdefault("arithmetic", {})[mode] = percent_check(selected)
            results[mode].append(
                dict(
                    code=code,
                    accepted=True,
                    complete=False,
                    targets=states,
                    pages=len(tables),
                    external_calls=0,
                    **audit,
                )
            )
    check(not source, "missing document")
    run = dict(run="ocr18_layer", scope="probe", modes=results)
    report([run])
    return run, dict(method=method, image=manifest["client"], visual="provisional", documents=evidence)


if __name__ == "__main__":
    run, audit = evaluate(Path(sys.argv[1]), Path(sys.argv[3]) if len(sys.argv) > 3 else None)
    for key, data in [("fields18", run), ("layer18", audit)]:
        (Path(sys.argv[2]) / (key + ".json")).write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
