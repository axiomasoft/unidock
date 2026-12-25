"""Replay only the frozen synthetic E13 windows, with optional offline CLI doubles."""
import argparse
from contextlib import contextmanager
import json
import resource
from pathlib import Path
import time

from adapters.providers.transports.direct import Settings
from adapters.providers.transports.hybrid import classify
from adapters.wire import require, sha
from experiments.verify_hybrid_report import OUT, score, summarize
from experiments.hybrid.trial import Approval, record, trial
from ops.scratch import Scratch


@contextmanager
def guard(action, decision):
    # Synthetic operator only. No simulated access to host data or external services.
    yield 1


def cpu_us():
    return round(sum(r.ru_utime + r.ru_stime for r in
                     map(resource.getrusage, (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN))) * 1e6)


def replay(root, rows, route, settings):
    results = []
    start, cpu = time.monotonic_ns(), cpu_us()
    with trial(root/route, direct=settings, create=True) as session:
        for row in rows:
            e = row["decision"]["evidence"]
            d = classify(dict(job=e["job"], observations=e["observations"], outcomes=[e["outcome"]]),
                         e["method"])
            grant = None
            if route != "local" and (row["document"], e["target"]) != ("limits", "C6"):
                grant = Approval(sha(record(d)), 1, int(time.time())+60, 2, route, True, True)
            session.process(d, grant, guard)
            audit = session.audit(d.key)
            if audit:
                require(audit["unit"] == "launch" and audit["quality"] == "candidate", "receipt")
                session.settle(d.key)
            result = session.issue(d, grant, guard)
            if route != "local":
                require(result["state"] == row["result"]["state"]
                        and result["reason"] == row["result"]["reason"], "transition")
            results.append(dict(document=row["document"], target=e["target"], cause=d.cause,
                                value=result.get("value"), local=d.local, confirmed=result["confirmed"],
                                sent=bool(audit), paid=0, address_match=result["address"] == row["address"]))
        metrics = score(results, True)
        calls, size = session.journal.execute(
            "SELECT count(*),coalesce(sum(bytes),0) FROM calls").fetchone()
        require(calls == metrics["sent"] == session.used(), "launches")
        metrics.update(simulated_launches=calls, tokens=None, usd8_per_1000=None,
                       request_bytes=size, cpu_us=cpu_us()-cpu,
                       ledger_bytes=sum(p.stat().st_size for p in (root/route).iterdir()),
                       elapsed_us=(time.monotonic_ns()-start)//1000)
        return metrics


def verify(result, control):
    require(result["mode"] == "isolated_double" and result["external_calls"] == 0
            and result["source"] == control["report_sha256"], "control")
    for route in ("local", "codex", "agy"):
        metrics = result[route]
        if route != "local" and metrics == {"status": "disabled"}:
            continue
        expected = control["local" if route == "local" else "hybrid"]
        require(all(metrics[k] == v for k, v in expected.items() if k != "simulated_usd8"),
                "paired score")
        require(metrics["simulated_launches"] == metrics["sent"]
                and metrics["simulated_usd8"] == 0 and metrics["tokens"] is None
                and metrics["usd8_per_1000"] is None, "usage")


def run(settings):
    control = json.loads((OUT/"hybrid.json").read_bytes())
    path = Path("corpus/runs")/(control["project"]+"-hybrid.json")
    require(sha(path.read_bytes()) == control["report_sha256"], "synthetic input")
    require(summarize(path) == control, "baseline")
    rows = json.loads(path.read_bytes())["rows"]
    result = dict(mode="isolated_double", source=control["report_sha256"], external_calls=0)
    with Scratch() as folder:
        for route in ("local", "codex", "agy"):
            if route != "local" and getattr(settings, route) is not True:
                result[route] = {"status": "disabled"}
                continue
            result[route] = replay(Path(folder), rows, route, settings)
    result["parent_peak_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result["child_peak_kib"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    verify(result, control)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", action="store_true")
    parser.add_argument("--agy", action="store_true")
    parser.add_argument("--check", action="store_true", help="verify the published paired scores")
    args = parser.parse_args()
    if args.check:
        if args.codex or args.agy:
            parser.error("--check cannot run simulations")
        saved = json.loads((OUT.parent/"18/direct.json").read_bytes())
        require(all("sent" in saved[key] for key in ("codex", "agy")), "routes")
        verify(saved, json.loads((OUT/"hybrid.json").read_bytes()))
    else:
        print(json.dumps(run(Settings(codex=args.codex, agy=args.agy)), indent=2))
