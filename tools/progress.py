"""Aggregate public counters for the fixed corpus. Never open original documents."""

import csv
import hashlib
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

from adapters.wire import require, unique

BASELINE = Path(__file__).resolve().parents[1] / "benchmarks/baseline"
CONTROL = {
    "pdf-placement.json": "4dfd46889470500f505e38915b538f7364a85fb039fc07941cedb3d4beb63844",
    "corpus-inventory.csv": "34b928a4ebe51980c84b0607c398292fce6d6e6b6e20ecd569b706d13e29dec2",
    "corpus-files.csv": "111da5c9e67322820a2d0b0da53ba21abd3e97953f19fdaf53edb1c03cb80352",
    "regression.json": "3b73fb074c9183f701a3e29014357e579067e127884c3d249f2abbb50ed9a261",
}
MODES = ["code", "ocr", "prepared", "combined", "retry", "tuned", "paddle", "llm", "vlm", "gpu", "codex", "agy"]
STATES = ("pair", "value", "wrong", "missing", "unknown")
PEAKS = {"ram_bytes", "vram_bytes", "disk_bytes", "worker_peak_kib", "parent_peak_kib"}
TIMES = {"seconds", "cpu_s"}
COUNTERS = (
    PEAKS
    | TIMES
    | {
        "items",
        "cells",
        "biff",
        "positions",
        "d18_pages",
        "pages",
        "words",
        "orientation_known",
        "orientation_errors",
        "digit_errors",
        "false_confirmations",
        "external_calls",
        "usd8",
        "tokens",
        "training_examples",
        "address_correct",
        "address_wrong",
        "conflicts",
    }
)


def baseline():
    for path, digest in CONTROL.items():
        require(hashlib.sha256((BASELINE / path).read_bytes()).hexdigest() == digest, "changed control")
    with (BASELINE / "corpus-inventory.csv").open() as meta, (BASELINE / "corpus-files.csv").open() as data:
        rows, groups = {}, {}
        for old, row in zip(csv.DictReader(meta), csv.DictReader(data), strict=True):
            code = row["code"]
            require(old["code"] == code and code not in rows, "inventory")
            groups[code] = (old["group"], old["declared"])
            rows[code] = dict(
                code=code,
                accepted=row["native"] == "accepted",
                complete=row["after"] == "stored",
                targets=["missing"] * int(row["estimate_fields"] or 0),
                false_confirmations=0,
                d18_pages=int(row["pages"]),
                seconds=float(row["first_s"]),
                **{k: int(row[k] or 0) for k in ("items", "cells", "biff", "positions")},
            )
    return rows, groups


def validate(rows, control):
    require(type(rows) is list and rows, "empty mode")
    result = {}
    for row in rows:
        require(
            type(row) is dict and not row.keys() - COUNTERS - {"code", "accepted", "complete", "targets", "analysis"},
            "unexpected data",
        )
        code = row.get("code")
        require(type(code) is str and code in control and code not in result, "unexpected or repeated code")
        for key in ("accepted", "complete"):
            require(row.get(key) is None or type(row[key]) is bool, "expected boolean")
        require(not row.get("complete") or row.get("accepted"), "complete without receipt")
        for key in COUNTERS & row.keys():
            number = row[key]
            if number is not None:
                require(
                    (type(number) is int or (type(number) is float and key in TIMES and math.isfinite(number)))
                    and number >= 0,
                    "invalid counter",
                )
        if row.get("orientation_known") is not None:
            require(row.get("pages") is not None and row["orientation_known"] <= row["pages"], "pages")
        n = len(control[code]["targets"])
        if "analysis" in row:
            require(row["analysis"] == "disabled" and "targets" not in row, "contradictory targets")
            targets = ["missing"] * n
        else:
            targets = row.get("targets", ["unknown"] * n)
        require(
            type(targets) is list and len(targets) == n and all(s in STATES for s in targets), "target count or state"
        )
        require(
            row.get("accepted") is not False or all(s in ("missing", "unknown") for s in targets),
            "refusal with results",
        )
        result[code] = dict(row, targets=targets)
        if row.get("address_correct") is not None and row.get("address_wrong") is not None:
            checked = row["address_correct"] + row["address_wrong"]
            require(targets.count("pair") <= row["address_correct"] and checked <= n, "address coverage")
        if row.get("accepted") is False:
            result[code]["complete"] = False
    return result


def ratio(a, b):
    return round(a / b, 8) if b else None


def summary(rows):
    states = Counter(s for r in rows for s in r["targets"])
    n = len(rows)
    accepted = sum(r.get("accepted") is True for r in rows)
    refused = sum(r.get("accepted") is False for r in rows)
    complete = sum(r.get("complete") is True for r in rows)
    verified = sum(
        r.get("complete") is True and r.get("false_confirmations") == 0 and set(r["targets"]) == {"pair"} for r in rows
    )
    answered = states["pair"] + states["value"] + states["wrong"]
    result = dict(
        inputs=n,
        accepted=accepted,
        refused=refused,
        unknown_receipt=n - accepted - refused,
        complete=complete,
        complete_fraction=ratio(complete, n),
        fully_correct=verified,
        unknown_completeness=sum(r.get("complete") is None for r in rows),
        labeled=sum(bool(r["targets"]) for r in rows),
        fields=states.total(),
        **{s: states[s] for s in STATES},
        value_correct=states["pair"] + states["value"],
        value_precision=ratio(states["pair"] + states["value"], answered),
        pair_precision=ratio(states["pair"], answered),
        pair_coverage=ratio(states["pair"], states.total()),
    )
    for key in sorted(COUNTERS):
        values = [r[key] for r in rows if r.get(key) is not None]
        if not values:
            continue
        if key == "training_examples":
            require(len(set(values)) == 1, "training set changed within mode")
        if len(values) != n:
            result[key + "_measured"] = len(values)
            continue
        result[key] = max(values) if key in PEAKS or key == "training_examples" else sum(values)
        if key in TIMES:
            result[key] = round(result[key], 6)
        if key == "external_calls":
            result["external_fraction"] = ratio(sum(v > 0 for v in values), n)
    result["usd_per_1000"] = ratio(result["usd8"], n * 100000) if "usd8" in result else None
    return result


def table(rows, groups):
    by_class = defaultdict(list)
    for code, row in rows.items():
        group, fmt = groups[code]
        for name in ("all", group, fmt, group + "/" + fmt):
            by_class[name].append(row)
    return {name: summary(items) for name, items in by_class.items()}


def compare(old, new):
    # Unknown on either side cannot show an improvement or regression.
    matched = [
        (a, b)
        for code in old
        for a, b in zip(old[code]["targets"], new[code]["targets"], strict=True)
        if "unknown" not in (a, b)
    ]
    gained = sum(a != "pair" and b == "pair" for a, b in matched)
    lost = sum(a == "pair" and b != "pair" for a, b in matched)
    delta = dict(compared_fields=len(matched), gained=gained, lost=lost, net_pairs=gained - lost if matched else None)
    correct = {"pair", "value"}
    delta["net_values"] = sum((b in correct) - (a in correct) for a, b in matched) if matched else None
    for key in ("accepted", "complete", "words", "orientation_known", "orientation_errors"):
        if all(r.get(key) is not None for rows in (old, new) for r in rows.values()):
            delta["net_" + key] = sum(new[c][key] - old[c][key] for c in old)
    return delta


def orientation_delta(rows, placement):
    # Compare coverage of pixel direction only on complete pages of the original probe.
    result = {}
    for code, row in rows.items():
        votes = placement["files"].get(code, {}).get("suggested_clockwise")
        if not votes or row.get("orientation_known") is None or sum(votes.values()) != row.get("pages"):
            continue
        known = row["pages"] - votes.get("unknown", 0)
        result[code] = dict(pages=row["pages"], previous_known=known, net_known=row["orientation_known"] - known)
    return result


def series(data, control, groups, history, placement):
    require(type(data) is dict and not data.keys() - {"scope", "run", "modes", "unavailable"}, "unexpected series key")
    name, scope, modes = data.get("run"), data.get("scope"), data.get("modes")
    require(type(name) is str and re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", name) and scope in ("probe", "package"), "run")
    reasons = data.get("unavailable", {})
    require(
        type(modes) is dict
        and modes
        and type(reasons) is dict
        and (modes.keys() | reasons.keys()) <= set(MODES)
        and not modes.keys() & reasons.keys()
        and all(type(v) is str and re.fullmatch("[a-z0-9_]{1,64}", v) for v in reasons.values()),
        "modes",
    )
    measurements = {m: validate(modes[m], control) for m in MODES if m in modes}
    codes = tuple(sorted(next(iter(measurements.values()))))
    require(all(set(rows) == set(codes) for rows in measurements.values()), "unpaired documents")
    reference = {c: control[c] for c in codes}
    result = dict(
        run=name,
        scope=scope,
        stage17=table(reference, groups),
        modes={},
        unavailable={m: reasons.get(m, "not_measured") for m in MODES if m not in modes},
    )
    seen: set[tuple[str, int]] = set()
    for mode, rows in measurements.items():
        totals = table(rows, groups)
        pairs = {(code, i) for code, r in rows.items() for i, status in enumerate(r["targets"]) if status == "pair"}
        scores = dict(
            totals=totals, first_observed_pairs=len(pairs - seen), documents={c: summary([rows[c]]) for c in codes}
        )
        seen.update(pairs)
        if mode != "code" and "code" in measurements:
            scores["vs_code"] = compare(measurements["code"], rows)
        if mode == "prepared" and "ocr" in measurements:
            scores["vs_ocr"] = compare(measurements["ocr"], rows)
        if mode not in ("code", "ocr", "prepared") and "prepared" in measurements:
            scores["vs_prepared"] = compare(measurements["prepared"], rows)
        if mode == "retry" and "combined" in measurements:
            scores["vs_combined"] = compare(measurements["combined"], rows)
        scores["vs_thumbnail"] = orientation_delta(rows, placement)
        if scope == "package":
            scores["vs_stage17"] = compare(reference, rows)
        key = (scope, codes, mode)
        if key in history:
            previous, old = history[key]
            scores["vs_previous"] = dict(run=previous, **compare(old, rows))
        history[key] = name, rows
        result["modes"][mode] = scores
    return result


def report(inputs):
    control, groups = baseline()
    inventory = json.loads((BASELINE / "regression.json").read_bytes())["regression"]["inventory_sha256"]
    placement = json.loads((BASELINE / "pdf-placement.json").read_bytes())
    runs: dict[str, dict] = {}
    history: dict[tuple, tuple[str, dict]] = {}
    for data in inputs:
        result = series(data, control, groups, history, placement)
        require(result["run"] not in runs, "duplicate run")
        runs[result["run"]] = result
    return dict(protocol="progress/1", inventory_sha256=inventory, stage17=table(control, groups), runs=runs)


if __name__ == "__main__":
    sources = (json.loads(Path(path).read_bytes(), object_pairs_hook=unique) for path in sys.argv[1:])
    print(json.dumps(report(sources), indent=2, allow_nan=False))
