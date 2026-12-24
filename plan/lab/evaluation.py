"""E10: offline recount. Prints aggregates only. Run without arguments for synthetic checks."""
import csv
import json
import math
import random
import statistics
import sys
from collections import defaultdict
from pathlib import Path


def check(actual, expected):
    if actual != expected:
        raise AssertionError((actual, expected))


def aligned(gold, pred):
    # Unit edit costs. Prefer more exact matches on ties. Use pre-normalized keys only.
    row = [(j, 0) for j in range(len(pred) + 1)]
    for i, key in enumerate(gold, 1):
        nxt = [(i, 0)]
        for j, candidate in enumerate(pred, 1):
            same = key == candidate
            cost, neg_tp = row[j - 1]
            nxt.append(min((cost + (not same), neg_tp - same),
                           (row[j][0] + 1, row[j][1]),
                           (nxt[-1][0] + 1, nxt[-1][1])))
        row = nxt
    return -row[-1][1]


def upper(n):
    return -math.expm1(math.log(0.05) / n)


def synthetic():
    gold = list(range(100))
    check(aligned(gold, [-1] + gold), 100)
    check(aligned(gold, gold + [-1] * 900), 100)
    check(aligned([1, 2], [2, 1]), 1)
    check(aligned(gold[:25], [-1] + gold[:9] + [-2] + gold[10:24]), 23)
    check(aligned([1, 1], [1]), 1)
    check(aligned([], []), 0)
    print(f"alignment F1: header={200/201:.2%}, spam={200/1100:.2%}")
    # Missing reference, known empty, false positives, missed document, correct subset.
    # An additional unavailable document counts only towards inventory in this example.
    sample = [(None, 400, None), (0, 0, 0), (0, 4, 0), (10, 0, 0), (20, 20, 18)]
    labeled = [r for r in sample if r[0] is not None]
    g, p, t = map(sum, zip(*labeled))
    check((len(labeled), g, p, t), (4, 30, 24, 18))
    check(statistics.mean(2*t/(g+p) for g,p,t in labeled if g), 0.45)
    print(f"mini: precision={t/p:.2%}, recall={t/g:.2%}, F1={2*t/(g+p):.2%}")
    for threshold in (0.02, 0.01, 0.005):
        n = math.floor(math.log(0.05) / math.log1p(-threshold)) + 1
        check(upper(n) < threshold <= upper(n - 1), True)
        print(f"zero failures: target<{threshold:.1%}, minimum={n}, upper={upper(n):.4%}")
    # Report 11, hypothetical figures in USD. Only incremental reuse counts.
    llm_page = (1120 * 2 + 250 * 10) / 1_000_000
    base = 0.0025
    with_ocr = base + 15 * 0.30 * 0.0015
    modes = [(base, 0.40, 0.65), (with_ocr, 0.20, 0.82),
             (with_ocr + 15 * 0.25 * llm_page, 0.08, 0.94),
             (base + 15 * llm_page, 0.05, 0.96)]
    for i, (machine, manual_rate, accepted) in enumerate(modes, 1):
        variable = machine + manual_rate * 1.50
        cpa = [(1150/10000 + (1-r)*variable + r*0.0003)/accepted for r in (0, 0.30)]
        print(f"M{i}: machine={machine:.6f}, CPA={cpa[0]:.4f}/{cpa[1]:.4f}")
    for n in (10000, 25000):
        for manual in (False, True):
            avoided = modes[2][0] + int(manual) * 0.08 * 1.5 - 0.0003
            print(f"M3: N={n}, manual avoided={manual}, break_even={500/n/avoided:.3%}")


def bootstrap(families):
    # Cluster draws. Keep every document of each drawn family together.
    units = [(sum(t for t, g in group), sum(g for t, g in group),
              sum(t/g for t, g in group), len(group)) for group in families.values()]
    rng = random.Random(11)
    micro, macro = [], []
    for _ in range(50_000):
        sample = rng.choices(units, k=len(units))
        t, g, recalls, count = map(sum, zip(*sample))
        micro.append(t/g)
        macro.append(recalls/count)
    for name, data in (("micro", micro), ("macro", macro)):
        data.sort()
        print(f"{name} recall 95% diagnostic: {data[1249]:.2%}..{data[48749]:.2%}")


def recount(root):
    def manifest(name):
        return json.loads((root / "resources/corpus" / name).read_text(encoding="utf-8"))

    def read(filename):
        with (root / "docs/dev" / filename).open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        index = {x["code"]: x for x in rows}
        check(len(rows), len(index))
        return index

    data = read("document-private-replay.csv")
    mixed = read("document-replay.csv")
    legacy = manifest("estimates/manifest.json")["fixtures"]
    common = manifest("common/manifest.json")["fixtures"]
    family = {x["code"]: x["cluster_id"] for x in legacy}
    check(set(family) == set(data), True)
    check(set(data) | set(mixed) == set(data) | {x["code"] for x in common}, True)
    check((len(data), len(mixed), len(data.keys() & mixed.keys())), (51, 29, 9))
    check(len({x["sha256"] for x in legacy + common}), 71)
    check((len(set(family.values())), len({x["family"] for x in common})), (50, 16))
    check([sum(int(r[k] or 0) for r in mixed.values()) for k in
           ("values","values_expected","word_cells","word_cells_expected","tp","fp","fn")],
          [873, 877, 54, 72, 19, 1, 14])
    print("sources=51+29-9=71, unique hashes=71, registered groups=50+16")
    rows = [(family[code], r["detected"], int(r["gold_positions"]) if r["gold_positions"] else None,
             int(r["positions"]), int(r["matched_names"]) if r["matched_names"] else None)
            for code, r in data.items()]
    labeled = [x for x in rows if x[2] is not None]
    positive = [x for x in labeled if x[2] > 0]
    check((len(labeled), len(positive), sum(x[3] for x in rows if x[2] is None)), (32,31,1277))
    check(sum(x[2] for x in positive if x[3] == 0), 105)
    check(tuple(sum(p == 0 and cond(g) for _,_,g,p,_ in rows)
                for cond in (lambda g: g is None, lambda g: g == 0, lambda g: bool(g))), (16,1,9))
    check((sum(x[4] for x in labeled),sum(x[2] for x in labeled),sum(x[3] for x in labeled)),
          (883,1072,1063))
    check(sum(p-t for _,fmt,g,p,t in labeled if fmt == "xls" and p == 155), 155)
    print("empty: no label=16, expected zero=1, missed=9; 155/180 unmatched outputs in one XLS")
    for mode in ("all", "without GSFX", "PDF"):
        chosen = [r for r in labeled if mode == "all" or
                  (mode == "without GSFX" and r[1] != "gsfx") or (mode == "PDF" and r[1] == "pdf")]
        gs, ps, ts = [sum(x[j] for x in chosen) for j in (2,3,4)]
        families = defaultdict(list)
        for key, _, g, p, t in chosen:
            check(0 <= t <= min(g,p), True)
            if g:
                families[key].append((t,g))
        macro = statistics.mean(t/g for _,_,g,_,t in chosen if g)
        print(f"{mode}: families GT>0={len(families)}, recall={ts}/{gs}={ts/gs:.2%}, "
              f"precision={ts}/{ps}={ts/ps:.2%}, macro recall={macro:.2%}, micro F1={2*ts/(gs+ps):.2%}")
        if mode != "PDF":
            bootstrap(families)


if __name__ == "__main__":
    synthetic()
    if len(sys.argv) > 1:
        recount(Path(sys.argv[1]))
