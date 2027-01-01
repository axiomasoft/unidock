"""Score observed OCR tables against caller-supplied control manifests (no hardcoded doc IDs or boxes)."""

import argparse
import importlib
import json
import re
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from jsonschema import Draft202012Validator

from adapters.host.projections.tables import Table, decimal
from benchmarks.corpus import ARCHIVE, check, documents, scan, sha
from benchmarks.storage import batch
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


def load_controls(path: Path | None) -> dict:
    """Load external visual control definitions JSON (returns empty mapping when omitted).

    Expected shape:
      {"documents": {"<code>": {"canvas": [w, h], "pdf_size": [pw, ph], "rotate_90_ccw": bool,
                                "controls": [{"index": int, "role": str, "kind": str, "page": int, "box": [l, t, r, b]}]}}}
    Also accepts a flat mapping `{"<code>": {...}}` without the top-level `"documents"` key.
    """
    if path is None:
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("controls manifest must be a JSON object")
    docs = raw.get("documents", raw)
    if not isinstance(docs, dict):
        raise ValueError("controls manifest 'documents' must be a JSON object")
    return docs


def normalize_control(entry):
    """Normalize a dict or tuple control entry into (index, role, page, box, kind)."""
    if isinstance(entry, dict):
        return (
            entry["index"],
            entry["role"],
            entry["page"],
            tuple(entry["box"]),
            entry.get("kind", "text"),
        )
    if len(entry) == 5:
        idx, role, page, box, kind = entry
        return idx, role, page, tuple(box), kind
    idx, role, page, box = entry
    return idx, role, page, tuple(box), "text"


SCHEMA = Draft202012Validator(
    json.loads((Path(__file__).resolve().parents[2] / "schemas/ocr/v1/observation.json").read_bytes())
)
MODES = {
    "ocr": ("ocr",),
    "prepared": ("prepared",),
    "combined": ("prepared", "ocr"),
    "retry": ("prepared", "ocr", "cell_block", "cell_line"),
}


def correct(text, expected, *, kind="text"):
    value = " ".join(text.split())
    if kind == "number":
        return decimal(value) == Decimal(str(expected))
    if kind == "index":
        return value.rstrip(".") == str(expected)
    if kind == "heading":
        value = re.sub(r"^([^\s:]+ [0-9]+): ", r"\1. ", value)
    elif kind == "percent_label":
        value = re.sub(r"^([^\s(]+) \(([0-9]+%)\)$", r"\1 \2", value)
    return value == expected


def inside(n, reading, page, box, *, geometry=None):
    if n != page:
        return False
    left, t, r, b = box
    geo = geometry or {}
    pdf_size = geo.get("pdf_size")
    canvas = geo.get("canvas")
    rotate_90_ccw = bool(geo.get("rotate_90_ccw", False))
    for word in reading.words:
        points = word["value"]["observation"]["pdf_mpt"]
        x, y = (sum(coords) / 4000 for coords in zip(*points, strict=True))
        if rotate_90_ccw:
            if not pdf_size or not canvas:
                raise ValueError("rotate_90_ccw requires pdf_size and canvas in geometry")
            pw, ph = pdf_size
            cw, ch = canvas
            u, v = (ph - y) * cw / ph, (pw - x) * ch / pw
        elif pdf_size:
            pw, ph = pdf_size
            cw, ch = canvas if canvas else (pw, ph)
            u, v = x * (cw / pw), (ph - y) * (ch / ph)
        elif canvas:
            cw, ch = canvas
            u, v = x, ch - y
        else:
            u, v = x, y
        if not (left <= u < r and t <= v < b):
            return False
    return bool(reading.words)


def score(gold, predictions, controls=(), *, geometry=None):
    states = ["missing"] * len(gold)
    counts = Counter(address_correct=0, address_wrong=0, conflicts=0)
    pairs = []
    for entry in controls:
        index, role, page, box, kind = normalize_control(entry)
        check(type(index) is int and 0 <= index < len(gold), "control index out of bounds")
        if role not in predictions:
            continue
        n, reading = predictions[role]
        address = inside(n, reading, page, box, geometry=geometry)
        value = correct(reading.text, gold[index], kind=kind)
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
    groups: defaultdict[int, list[dict]] = defaultdict(list)
    structure = {}
    counts: Counter[str] = Counter()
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
                        abs(a * u + c * y + e - px / 1000) < 0.00051 and abs(b * u + d * y + f - py / 1000) < 0.00051,
                        "geometry",
                    )
        groups[n].append(item)
    check(groups.keys() == structure.keys() and counts["region"] == len(groups), "missing page")
    tables = {n: Table(items) for n, items in groups.items()}
    for _n, table in tables.items():
        local = set()
        for item in table.cells.values():
            obs = item["value"]["observation"]
            for mode, attempt in obs.get("attempts", {}).items():
                if attempt["status"] != "read":
                    check(mode not in obs["readings"], "failed retry")
                    continue
                a, b, c, d, e, f = map(float, attempt["crop_to_deskew"])
                if table.layout is None:
                    raise ValueError("missing table layout for retry")
                g, h, i, j, k, ty = map(float, table.layout["inverse"])
                for word in obs["readings"][mode]["words"]:
                    w = table.items[word]["value"]["observation"]
                    check(word not in local and w["profile"] == mode, "local identity")
                    local.add(word)
                    for (u, y), (px, py) in zip(w["px"], w["pdf_mpt"], strict=True):
                        x, z = a * u + c * y + e, b * u + d * y + f
                        check(
                            abs(g * x + i * z + k - px / 1000) < 0.00051
                            and abs(h * x + j * z + ty - py / 1000) < 0.00051,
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


def evaluate(folder, *, controls_path: Path | None = None, policy=None):
    active_policy = policy if policy is not None else _NullPolicy()
    controls_map = load_controls(controls_path)
    index, files = scan(ARCHIVE, True)
    source = {doc["sha"]: doc["code"] for doc in documents(index) if doc["format"] == "pdf"}
    fixtures = json.loads(files["evaluator/estimates/manifest.json"])["fixtures"]
    paths = {f["code"]: f["gold_path"] for f in fixtures}
    method = sha(Path("engines/ocr/method.lock").read_bytes())
    manifest, rows = batch.read_run(folder)
    results: dict[str, list[dict]] = {m: [] for m in MODES}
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
        doc_ctrl = controls_map.get(code) or {}
        doc_controls = doc_ctrl.get("controls", ()) if isinstance(doc_ctrl, dict) else ()
        entry = evidence[code] = dict(
            records=counts,
            controls=len(doc_controls),
            proposals={mode: len(found) for mode, found in predictions.items()},
            seconds=row["seconds"],
            disk_bytes=(folder / row["details"]).stat().st_size,
        )
        for mode, selected in predictions.items():
            states, audit, pairs = score(
                gold, selected, doc_controls, geometry=doc_ctrl if isinstance(doc_ctrl, dict) else None
            )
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
    return run, dict(
        method=method, image=manifest["client"], visual="external" if controls_path else "none", documents=evidence
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("out_dir", type=Path)
    parser.add_argument("--controls", type=Path, default=None, help="Optional external controls JSON manifest")
    parser.add_argument("--policy", default=None, help="Optional external policy 'module:attr'")
    args = parser.parse_args()
    run, audit = evaluate(args.run_dir, controls_path=args.controls, policy=load_policy(args.policy))
    for key, data in [("ocr_fields", run), ("ocr_layer", audit)]:
        (args.out_dir / (key + ".json")).write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
