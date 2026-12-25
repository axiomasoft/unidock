"""Score a fixed regression subset. Only this evaluator sees labels and visual control boxes."""

import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import importlib
import json
from pathlib import Path
import re

from jsonschema import Draft202012Validator

from adapters.host.projections.tables import Table, decimal
from benchmarks.storage import batch
from benchmarks.corpus import ARCHIVE, check, documents, scan, sha
from benchmarks.ocr.pdf_scan import SCAN
from tools.progress import report


class _NullPolicy:
    """Default domain-neutral policy when no external D12 policy is passed."""

    def extract(self, tables, profiles):
        return {}

    def check_arithmetic(self, code, tables, profiles, selected):
        return None


def load_policy(spec: str | None):
    """Dynamically loads an optional external policy factory/object via `module:attr`."""
    if not spec:
        return _NullPolicy()
    mod_name, sep, attr_name = spec.partition(":")
    if not sep or not mod_name or not attr_name:
        raise ValueError("policy spec must be 'module:attribute'")
    attr = getattr(importlib.import_module(mod_name), attr_name)
    return attr() if callable(attr) else attr

SCHEMA = Draft202012Validator(
    json.loads((Path(__file__).resolve().parents[2] / "schemas/ocr/v1/observation.json").read_bytes())
)
SSR1 = "EST-PDF-SSR-001"
SSR2 = "EST-PDF-SSR-002"
SSR = "EST-PDF-SSR-003"
COM = "EST-PDF-COM-001"
MODES = {
    "ocr": ("ocr",),
    "prepared": ("prepared",),
    "combined": ("prepared", "ocr"),
    "retry": ("prepared", "ocr", "cell_block", "cell_line"),
}
# Original-page visual references measured independently from Poppler renders.
# These never enter the projector. Indices in FIELDS order.
# SCAN upright at 1710x1209, SSR at 1500x1200, COM at 595.08x841.68 pt,
# SSR1 at 595.0x841.0 pt, SSR2 at 615.36x844.08 pt. Top left, half-open.
CONTROLS = {
    SCAN: [
        (0, "section1", 2, (105, 244, 410, 271)),
        (3, "section2", 3, (110, 981, 400, 1010)),
        (11, "tax", 13, (300, 607, 419, 635)),
    ],
    SSR1: [
        (1, "ssr8_pos1", 1, (58, 372, 86, 389)),
        (3, "ssr8_total1", 1, (498, 372, 558, 386)),
        (5, "ssr8_pos2", 1, (58, 523, 86, 543)),
        (7, "ssr8_total2", 1, (498, 523, 558, 538)),
    ],
    SSR2: [
        (1, "ssr8_pos1", 1, (48, 275, 68, 287)),
        (3, "ssr8_total1", 1, (495, 275, 540, 287)),
        (15, "ssr8_pos2", 1, (48, 408, 68, 418)),
        (17, "ssr8_total2", 1, (495, 408, 540, 418)),
        (22, "ssr8_pos3", 1, (48, 506, 68, 518)),
        (24, "ssr8_total3", 1, (495, 506, 540, 518)),
        (25, "ssr8_pos4", 1, (48, 526, 68, 538)),
        (27, "ssr8_total4", 1, (495, 526, 540, 538)),
        (31, "ssr8_pos5", 1, (48, 576, 68, 588)),
        (33, "ssr8_total5", 1, (495, 576, 540, 588)),
        (38, "ssr8_pos6", 1, (48, 660, 68, 672)),
        (40, "ssr8_total6", 1, (495, 660, 540, 672)),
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
    COM: [
        (1, "com_pos1", 1, (58, 259, 79, 303)),
        (2, "com_name1", 1, (78, 259, 306, 303)),
        (3, "com_unit1", 1, (305, 259, 326, 303)),
        (4, "com_qty1", 1, (325, 259, 399, 303)),
        (5, "com_price1", 1, (399, 259, 464, 303)),
        (6, "com_total1", 1, (463, 259, 547, 303)),
        (7, "com_pos2", 1, (58, 301, 79, 344)),
        (8, "com_name2", 1, (78, 301, 306, 344)),
        (9, "com_unit2", 1, (305, 301, 326, 344)),
        (10, "com_qty2", 1, (325, 301, 399, 344)),
        (11, "com_price2", 1, (399, 301, 464, 344)),
        (12, "com_total2", 1, (463, 301, 547, 344)),
        (13, "com_pos3", 1, (58, 342, 79, 403)),
        (14, "com_name3", 1, (78, 342, 306, 403)),
        (15, "com_unit3", 1, (305, 342, 326, 403)),
        (16, "com_qty3", 1, (325, 342, 399, 403)),
        (17, "com_price3", 1, (399, 342, 464, 403)),
        (18, "com_total3", 1, (463, 342, 547, 403)),
        (19, "com_pos4", 1, (58, 401, 79, 457)),
        (20, "com_name4", 1, (78, 401, 306, 457)),
        (21, "com_unit4", 1, (305, 401, 326, 457)),
        (22, "com_qty4", 1, (325, 401, 399, 457)),
        (23, "com_price4", 1, (399, 401, 464, 457)),
        (24, "com_total4", 1, (463, 401, 547, 457)),
        (25, "com_grand_label", 1, (78, 455, 306, 471)),
        (26, "com_grand_total", 1, (463, 455, 547, 471)),
    ],
}


def correct(role, text, expected):
    value = " ".join(text.split())
    if role.startswith(("amount", "com_qty", "com_price", "com_total", "com_grand_total", "ssr8_total")):
        return decimal(value) == Decimal(expected)
    if role.startswith("ssr8_pos"):
        return value.rstrip(".") == expected
    if role.startswith("section"):
        value = re.sub(r"^([^\s:]+ [0-9]+): ", r"\1. ", value)
    if role == "tax":
        value = re.sub(r"^([^\s(]+) \(([0-9]+%)\)$", r"\1 \2", value)
    return value == expected


def inside(code, n, reading, page, box):
    if n != page:
        return False
    l, t, r, b = box
    for word in reading.words:
        points = word["value"]["observation"]["pdf_mpt"]
        x, y = (sum(coords) / 4000 for coords in zip(*points, strict=True))
        if code == SCAN:
            u, v = (841 - y) * 1710 / 841, (595 - x) * 1209 / 595
        elif code == COM:
            u, v = x, 841.68 - y
        elif code == SSR1:
            u, v = x, 841.0 - y
        elif code == SSR2:
            u, v = x, 844.08 - y
        else:
            u, v = x, 1200 - y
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
                if it["value"]["observation"].get("profile") in ("cell_block", "cell_line")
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


def evaluate(folder, visual=None, *, policy=None):
    active_policy = policy if policy is not None else _NullPolicy()
    index, files = scan(ARCHIVE, True)
    source = {doc["sha"]: doc["code"] for doc in documents(index) if doc["format"] == "pdf"}
    fixtures = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
    paths = {f["code"]: f["gold_path"] for f in fixtures}
    method = sha(Path("engines/ocr/method.lock").read_bytes())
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
        predictions = {m: active_policy.extract(tables, profiles) for m, profiles in MODES.items()}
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
            arith = active_policy.check_arithmetic(code, tables, MODES[mode], selected)
            if arith is not None:
                entry.setdefault("arithmetic", {})[mode] = arith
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
    run = dict(run="ocr_layer", scope="probe", modes=results)
    report([run])
    return run, dict(method=method, image=manifest["client"], visual="provisional", documents=evidence)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("out_dir", type=Path)
    parser.add_argument("visual", type=Path, nargs="?", default=None)
    parser.add_argument("--policy", default=None, help="Optional external policy 'module:attr'")
    args = parser.parse_args()
    run, audit = evaluate(args.run_dir, args.visual, policy=load_policy(args.policy))
    for key, data in [("ocr_fields", run), ("ocr_layer", audit)]:
        (args.out_dir / (key + ".json")).write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
