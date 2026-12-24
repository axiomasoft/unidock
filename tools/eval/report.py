"""Denominators and thresholds are independent of the subject-specific scorer."""

import math
from collections import Counter

from .study import POLICY, paired


def summarize(rows):
    counts = Counter()
    for r in rows:
        counts.update(r["details"])
    outcomes = Counter(r["status"] for r in rows)
    costs = Counter()
    for r in rows:
        costs.update(r["metrics"])
    exact = sum(r["result"]["exact"] for r in rows)
    unsafe = sum(r["result"]["critical"] > 0 for r in rows)

    def quantile(key, p):
        data = sorted(r["metrics"][key] for r in rows if key in r["metrics"])
        return data[math.ceil(p * len(data)) - 1] if data else None

    tp = counts["tp"]
    denom = 2 * tp + counts["fp"] + counts["fn"]
    eligible = [r for r in rows if not r["result"]["mask"]]
    micro = tp / counts["expected"] if counts["expected"] else None
    macro = [
        r["result"]["tp"] / r["details"]["expected"]
        for r in eligible
        if r["details"]["expected"]
    ]
    return dict(
        exact=exact,
        unsafe=unsafe,
        assigned=len(rows),
        unscorable=len(rows) - len(eligible),
        accessible=len(rows) - outcomes["denied"],
        returned_ok=outcomes["ok"] + outcomes["partial"],
        exact_given_output=exact / (outcomes["ok"] + outcomes["partial"])
        if outcomes["ok"] + outcomes["partial"]
        else None,
        precision=tp / (tp + counts["fp"]) if tp + counts["fp"] else None,
        recall=tp / (tp + counts["fn"]) if tp + counts["fn"] else None,
        statuses=dict(outcomes),
        fields=dict(counts),
        micro_joint=micro,
        macro_joint=sum(macro) / len(macro) if macro else None,
        f1=2 * tp / denom if denom else None,
        cpu_ms=costs["cpu_ms"],
        peak_mib=max(r["metrics"].get("peak_mib", 0) for r in rows),
        p50_ms=quantile("wall_ms", 0.5),
        p95_ms=quantile("wall_ms", 0.95),
        review_ms=costs["review_ms"],
        launches=costs["launches"],
        calls=costs["calls"],
        usd8=costs["usd8"],
        frozen_usd8=costs["frozen"],
        unknown_price=costs["unpriced"],
        usd8_per_exact=costs["usd8"] / exact
        if exact and not costs["unpriced"]
        else None,
    )


def report(rows):
    result = {}
    for route in sorted({r["route"] for r in rows}):
        subset = [r for r in rows if r["route"] == route]
        summary = summarize(subset)
        summary["classes"] = {
            s: summarize([r for r in subset if r["stratum"] == s])
            for s in POLICY["strata"]
        }
        result[route] = summary
    pairs = {}
    for track in POLICY["tracks"]:
        first, second = [track + "/" + p for p in POLICY["primary"]]
        comparison = paired(rows, first, second)
        stops = set(comparison["stops"])
        for s in POLICY["strata"]:
            candidate = result[first]["classes"][s]
            baseline = result[second]["classes"][s]
            if candidate["unsafe"] > POLICY["max_false_confirmations_per_class"]:
                stops.add("unsafe/" + s)
            if (candidate["micro_joint"] or 0) < POLICY["min_joint_per_class"]:
                stops.add("joint/" + s)
            if (
                candidate["exact"]
                < baseline["exact"]
                - candidate["assigned"] * POLICY["max_loss_per_class"]
            ):
                stops.add("loss/" + s)
        for k in ("peak_mib", "wall_ms", "cpu_ms"):
            if any(
                r["metrics"].get(k, 0) > POLICY["limits"][k]
                for r in rows
                if r["route"] == first
            ):
                stops.add("limit/" + k)
        comparison["stops"] = sorted(stops | {"simulation"})
        pairs[track] = comparison
    return dict(routes=result, primary=pairs)


def markdown(report):
    lines = [
        "# D15 · Синтетическая матрица",
        "",
        "В каждом маршруте 60 искусственных семейств. Ресурсы и цены заданы имитатором. Внешних вызовов и списаний нет.",
        "Первый столбец результата показывает число целиком верных документов, второй — число документов с ложным подтверждением. Время в мс. Прочерк означает неизвестную цену.",
        "",
        "| Маршрут | Верно | Опасно | FP | FN | CPU | МиБ | p50 | p95 | USD-8 | Резерв | Запуски | Исходы |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for name, r in report["routes"].items():
        fields = r["fields"]
        states = ", ".join(f"{k} {v}" for k, v in sorted(r["statuses"].items()))
        price = "—" if r["unknown_price"] else r["usd8"]
        lines.append(
            f"| {name} | {r['exact']} | {r['unsafe']} | {fields.get('fp', 0)} | {fields.get('fn', 0)} | "
            f"{r['cpu_ms']} | {r['peak_mib']} | {r['p50_ms']} | {r['p95_ms']} | {price} | "
            f"{r['frozen_usd8']} | {r['launches']} | {states} |"
        )
    return "\n".join(lines) + "\n"
