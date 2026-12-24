"""Agelto scoring side. Gold is passed here only after sealing all trial responses."""

from collections import Counter
from decimal import Decimal, InvalidOperation

from adapters.wire import require, sha


def align(expected, actual):
    """Minimum edit distance, then most matches. Price never chooses a row."""

    def key(r):
        return r["number"], r["name"]

    # Cost, negative count, ambiguity (capped), operation. Trace back one optimum.
    cells = {(0, 0): (0, 0, 1, "")}
    for i in range(len(expected) + 1):
        for j in range(len(actual) + 1):
            if not (i or j):
                continue
            candidates = []
            for di, dj, op in [(1, 1, "pair"), (1, 0, "drop"), (0, 1, "extra")]:
                if i < di or j < dj:
                    continue
                prev = cells[i - di, j - dj]
                same = op == "pair" and key(expected[i - 1]) == key(actual[j - 1])
                candidates.append(
                    (prev[0] + int(not same), prev[1] - int(same), prev[2], op)
                )
            best = min(candidates, key=lambda x: x[:2])
            cells[i, j] = (
                *best[:2],
                min(2, sum(c[2] for c in candidates if c[:2] == best[:2])),
                best[3],
            )
    i, j = len(expected), len(actual)
    count = -cells[i, j][1]
    return count, cells[i, j][2] > 1


def same_value(left, right):
    if left["state"] != right["state"]:
        return False
    if left["state"] != "present":
        return left.get("value") is None and right.get("value") is None
    a, b = left["value"], right["value"]
    if type(a) is not str or type(b) is not str:
        return False
    try:
        a, b = Decimal(a.replace(",", ".")), Decimal(b.replace(",", "."))
    except InvalidOperation:
        return False
    return a.is_finite() and b.is_finite() and a == b


def score(slot, gold, version):
    require(version in ("literal/1", "decimal/1"), "scoring version")
    require(
        slot["status"] in ("ok", "partial") or slot["answer"] is None, "blocked answer"
    )
    data = slot["answer"] or []
    counts = Counter()
    mask = {}
    rows = [] if gold is None else gold
    if gold is None:
        mask["unscorable"] = 1
    # Match the estimate and physical row once, without inspecting its numbers.
    remaining = dict(enumerate(data))
    for pos, row in enumerate(rows):
        if row["state"] in ("unknown", "illegible"):
            mask[row["state"]] = mask.get(row["state"], 0) + 1
        key = (row["estimate"], row["address"])
        matches = [
            i for i, r in remaining.items() if (r["estimate"], r["address"]) == key
        ]
        if len(matches) > 1:
            counts["ambiguous"] += 1
        if not matches:
            if row["state"] not in ("unknown", "illegible"):
                counts["fn"] += 1
            continue
        i = matches[0]
        found = remaining.pop(i)
        if row["state"] in ("unknown", "illegible"):
            continue
        address = (
            all(row[k] == found[k] for k in ("geometry", "source", "number", "name"))
            and row["source"] == slot["source"]
        )
        value = same_value(row, found)
        domain = all(row[k] == found[k] for k in ("unit", "scale", "formula", "basis"))
        spelling = row["lexeme"] == found["lexeme"]
        counts.update(
            address=int(address),
            value=int(value),
            domain=int(domain),
            strict=int(address and pos == i),
            spelling=int(spelling),
        )
        if address and value and domain and (spelling or version == "decimal/1"):
            counts["ordered_tp"] += int(pos == i)
            counts["tp"] += 1
        else:
            counts["fn"] += 1
            counts["fp"] += 1
            counts["critical"] += int(found["confirmed"])
    if gold is not None:
        counts["fp"] += len(remaining)
        counts["critical"] += sum(int(r["confirmed"]) for r in remaining.values())
    aligned = 0
    for estimate in {r["estimate"] for r in rows}:
        matched, ambiguous = align(
            *[[r for r in group if r["estimate"] == estimate] for group in (rows, data)]
        )
        aligned += matched
        counts["ambiguous"] += int(ambiguous)
    counts.update(
        aligned=aligned,
        expected=sum(r["state"] not in ("unknown", "illegible") for r in rows),
        returned=len(data),
        masked=sum(mask.values()),
        empty_correct=int(gold == [] and slot["answer"] == []),
    )
    exact = (
        slot["status"] == "ok"
        and slot["answer"] is not None
        and not mask
        and counts["ordered_tp"] == len(rows)
        and not (counts["fn"] or counts["fp"] or counts["ambiguous"])
    )
    result = dict(
        v=1,
        slot=slot["slot"],
        algorithm=version,
        tp=counts["tp"],
        fp=counts["fp"],
        fn=counts["fn"],
        critical=counts["critical"],
        exact=exact,
        mask=mask,
        details=sha(counts),
    )
    return result, dict(counts)
