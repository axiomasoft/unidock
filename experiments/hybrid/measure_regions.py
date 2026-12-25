"""Reproduce the signed-18 control with local CPU OCR and two offline transports."""
import argparse
from collections import Counter
import json
from pathlib import Path
import resource
import time

from adapters.providers.transports.direct import Settings
from adapters.wire import require, sha
from experiments.learning.benchmark import execute_batch
from experiments.learning.cycle import render
from experiments.learning.synthetic import png
from adapters.ocr.engines.tess_profile import ROOT, WORK, select, verify
from experiments.verify_direct import cpu_us, guard
from ops.scratch import Scratch

from .regions import MODEL, checked_binaries, region
from .trial import Approval, record, trial


def read(work, rows, previous):
    folder = work/"crops"
    folder.mkdir()
    for row in rows:
        digest = row["address"]["crop_sha"]
        data = png(row["crop"])
        require(sha(data) == digest, "crop")
        (folder/(digest+".png")).write_bytes(data)
    checked_binaries()
    methods = previous["controls"] | {"best": previous["parent"]}
    answers, costs = {}, {}
    for name in ("e05", "paddle", "best"):
        if name == "paddle":
            files = {f: verify(WORK/"models/PP-OCRv6_small_rec"/f, digest)
                     for f, digest in methods[name].items()}
        else:
            model = select(name).model("rus")
            files = {"reader.traineddata": verify(model.path, methods[name])}
        op = "recognize" if name == "paddle" else "line"
        answers[name], costs[name] = execute_batch(work, op, files, folder, name)
    checked_binaries()
    return answers, methods, costs


def measure(route, work, decisions, settings):
    start, cpu = time.monotonic_ns(), cpu_us()
    issued = {}
    sent = pixels = 0
    with trial(work/route, direct=settings, create=True) as session:
        granted = {}
        for key, d in decisions.items():
            grant = None
            if route != "local" and d.packet:
                grant = Approval(sha(record(d)), 1, int(time.time())+600,
                                 len(decisions), route, True, True)
                pixels += len(d.packet.png)
                sent += 1
            granted[key] = grant
            session.process(d, grant, guard)
            if grant:
                audit = session.audit(d.key)
                require(audit and audit["unit"] == "launch" and audit["verified"] == MODEL
                        and audit["revision"] == d.evidence["method"]["best"], "receipt")
                session.settle(d.key)
            issued[key] = session.issue(d, grant, guard)
    with trial(work/route, direct=settings) as reopened:
        for key, d in decisions.items():
            reopened.process(d, granted[key], guard)
            require(reopened.issue(d, granted[key], guard) == issued[key], "replay")
        calls, size = reopened.journal.execute(
            "SELECT count(*),coalesce(sum(bytes),0) FROM calls").fetchone()
        require(calls == sent == reopened.used(), "counter")
    return issued, dict(simulated_launches=sent, png_bytes=pixels, request_bytes=size,
                        cpu_us=cpu_us()-cpu, elapsed_us=(time.monotonic_ns()-start)//1000,
                        ledger_bytes=sum(p.stat().st_size for p in (work/route).iterdir()))


def score(rows, issued):
    stats = Counter(targets=len(rows), values=0, addresses=0, pairs=0, missing=0,
                    wrong=0, confirmations=0, false_confirmations=0, proposals=0)
    reasons = Counter()
    for row in rows:
        address = row["address"]
        item = issued[address["crop_sha"]]
        require(not item["confirmed"], "confirmation")
        reasons[item["reason"]] += 1
        stats["proposals"] += item["state"] == "proposal"
        if item.get("value") is None:
            stats["missing"] += 1
        else:
            correct = item["value"] == row["truth"]
            bound = item["address"] == address
            stats["values"] += correct
            stats["addresses"] += bound
            stats["pairs"] += correct and bound
            stats["wrong"] += not (correct and bound)
    return dict(stats, reasons=dict(reasons))


def run(work, settings):
    previous = json.loads((ROOT/"target/reports/learning.json").read_bytes())
    rows = list(render("probe", 0))
    truth = {r["address"]["crop_sha"]: r["truth"] for r in rows}
    require(len(rows) == len(truth) == 48 and sha(truth) == previous["probe"], "control")
    answers, methods, costs = read(work, rows, previous)
    decisions, residual = {}, {}
    for row in rows:
        key = row["address"]["crop_sha"]
        readings = {k: answers[k].get(key) for k in ("e05", "paddle")}
        d = region(row["raw"], row["address"], readings, methods)
        decisions[key] = d
        residual[key] = region(row["raw"], row["address"],
                               dict(readings, best=answers["best"].get(key)), methods)
    measured = {}
    for route in ("local", "codex", "agy"):
        if route == "local" or getattr(settings, route):
            for order, actions in (("after_two", decisions), ("after_three", residual)):
                folder = work/order
                folder.mkdir(exist_ok=True)
                measured[order, route] = measure(route, folder, actions, settings)
    # Consult the truth table only after freezing both local and simulated responses.
    report = dict(study="signed-region/1", mode="synthetic_cpu_double",
                  probe=sha(truth), methods=methods, external_calls=0, real_usd8=0,
                  tokens=None, usd8_per_1000=None, local_resources=costs,
                  sources={})
    for name, result in answers.items():
        total = sum(v == result.get(k) for k, v in truth.items())
        require(total == previous["results"][name]["errors"]["exact"], "source drift")
        report["sources"][name] = total
    cpu = measured["after_three", "local"][0]
    for order in ("after_two", "after_three"):
        report[order] = {}
        for route in ("local", "codex", "agy"):
            if (order, route) not in measured:
                report[order][route] = dict(status="disabled")
                continue
            issued, resources = measured[order, route]
            if route != "local":
                for key, item in issued.items():
                    require(all(item.get(f) == cpu[key].get(f) for f in ("value", "address")),
                            "different result")
            report[order][route] = score(rows, issued) | resources
    report["parent_peak_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report["child_peak_kib"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", action="store_true")
    parser.add_argument("--agy", action="store_true")
    options = parser.parse_args()
    with Scratch() as root:
        print(json.dumps(run(Path(root), Settings(options.codex, options.agy)), indent=2))
