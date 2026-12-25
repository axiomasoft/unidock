"""Recompute the paired synthetic trial or verify its published counters."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re

from benchmarks.corpus import ROOT, check

from adapters.providers.transports.hybrid import classify
from adapters.providers.protocol import CHANNELS, Packet
from adapters.wire import encode, sha
from experiments.hybrid.books import book

OUT = ROOT / "target/reports/hybrid"
BASELINE = ROOT / "benchmarks/baseline/regression.json"
# Kept out of both the planner and the isolated worker. None = no numeric gold.
EXPECTED = {
    "clean": [("literal", "0"), ("cache_consistent", "15")],
    "review": [("cache_absent", "21"), ("cache_conflict", "11")],
    "limits": [("absent", None), ("cache_empty", "7"), ("error", None),
               ("unsupported_formula", "1"), ("hidden", "6"), ("cache_absent", "7"),
               ("cache_absent", "5"), ("invalid", None)],
}
FAULTS = dict(lost=1, frozen=2, late_paid=1, physical=1, revoked_before_send=1,
              lag_blocked=2, denied_after=2, independent=1, epoch=2, replays=12)


def pairs():
    for name, cells in EXPECTED.items():
        for n, (cause, gold) in enumerate(cells, 1):
            yield name, n, cause, gold


def score(rows, hybrid):
    count = correct = sent = paid = confirmed = false = labeled = 0
    incomplete = set()
    for row, (name, n, cause, gold) in zip(rows, pairs(), strict=True):
        check((row["document"], row["target"], row["cause"]) == (name, f"C{n}", cause), "inventory")
        value = row["value"] if hybrid else row["local"]
        count += value is not None
        labeled += gold is not None
        if value is not None and value == gold and row["address_match"]:
            correct += 1
        else:
            incomplete.add(name)
        if hybrid:
            sent += row["sent"]
            paid += row["paid"]
            confirmed += row["confirmed"]
            false += row["confirmed"] and (value != gold or not row["address_match"])
    return dict(targets=len(rows), numeric_gold=labeled, covered=count, correct_pairs=correct,
                wrong=count-correct, remaining=len(rows)-count, documents=len(EXPECTED),
                complete=len(EXPECTED)-len(incomplete), sent=sent, simulated_usd8=paid,
                real_usd8=0, confirmations=confirmed, false_confirmations=false)


def verify(summary):
    cap_path = OUT.parent / "capacity/capacity.json"
    base = json.loads((cap_path if cap_path.is_file() else BASELINE).read_bytes())
    check(summary["protocol"] == "hybrid/13" and summary["images"] == base["images"], "control")
    check(summary["rules"] == "grid-review/1" and summary["method"]["handler"]["version"] == "2"
          and summary["inputs"] == {name: sha(book(name)) for name in EXPECTED}, "profile")
    check(summary["faults"] == FAULTS and summary["restored"] == summary["project"]+"copy", "recovery")
    check(summary["request_bytes"] == 922 and re.fullmatch("[a-f0-9]{64}", summary["report_sha256"]),
          "request size or digest")
    rows = summary["rows"]
    check(len(set(row["address_sha"] for row in rows)) == 12, "duplicate")
    for row in rows:
        for field in ("basis", "address_sha", "observation_sha"):
            check(re.fullmatch("[a-f0-9]{64}", row[field]), "digest")
        check((row["state"] == "local" and row["local"] == row["value"] == row["candidate"]
               or row["state"] == "proposal" and row["value"] is not None and row["local"] is None
               or row["state"] in ("gap", "refused") and row["value"] is row["local"] is None)
              and (row["state"] == "refused" or row["reason"] == row["cause"]), "state")
        check(row["address_match"] and row["confirmed"] is False
              and row["sent"] == (row["state"] == "proposal") == bool(row["paid"]), "effect")
    check(Counter(row["state"] for row in rows) == dict(local=2, proposal=2, gap=6, refused=2)
          and [r["reason"] for r in rows if r["state"] == "refused"] == ["no_grant", "budget"],
          "transitions")
    check(rows[3]["cache"] == rows[3]["candidate"] == "99" and rows[3]["local"] is None
          and rows[3]["value"] == "11" and rows[2]["cache"] is None, "observation changed")
    for hybrid, key in enumerate(("local", "hybrid")):
        result = score(rows, hybrid)
        check(result == summary[key] and result["correct_pairs"] == 2+2*hybrid
              and result["wrong"] == 0 and result["complete"] == 1+hybrid
              and result["sent"] == result["simulated_usd8"] == 2*hybrid, "score")
    check(0 < summary["local_us"] < summary["hybrid_us"], "timing")


def summarize(path):
    raw = json.loads(path.read_bytes())
    out = {k: raw[k] for k in ("protocol", "images", "project", "restored", "faults", "local_us")}
    out.update(report_sha256=sha(path.read_bytes()), hybrid_us=raw["local_us"]+raw["extra_us"])
    calls = []
    rows = []
    out["rules"] = raw["rows"][0]["decision"]["rules"]
    out["method"] = raw["rows"][0]["decision"]["evidence"]["method"]
    out["inputs"] = {name: sha(book(name)) for name in EXPECTED}
    for row, (name, n, _, _) in zip(raw["rows"], pairs(), strict=True):
        decision, result = row["decision"], row["result"]
        e = decision["evidence"]
        window = dict(job=e["job"], observations=e["observations"], outcomes=[e["outcome"]])
        d = classify(window, e["method"])
        check(d.record() == decision and result["basis"] == sha(decision), "binding")
        target = e["observations"][e["target"]]
        address = target["address"]
        check(e["method"] == out["method"] and decision["rules"] == out["rules"]
              and e["outcome"]["verification"] in (None, "unresolved"), "method or verdict")
        check(address == row["address"] and address["ref"] == f"row{n}"
              and address["selector"] == {"cell": f"C{n}"} and address["part"] == "sheet1"
              and target["original_sha"] == sha(book(name)) and e["target"] == f"C{n}", "source")
        audit = row["audit"]
        if audit:
            check(name == "review" and [op for op, _ in audit["steps"]] == ["arm", "call.armed"]
                  and audit["quality"] == "candidate" and audit["transport"] == "received"
                  and audit["cap"] == 2 and audit["paid"] == audit["usage"] == 1
                  and audit["unit"] == "USD-8" and audit["verified"] == "integer-double"
                  and audit["revision"] == "1" and audit["account"] == "synthetic", "receipt")
            x, op, y = [("3", "*", "7"), ("2", "+", "9")][n-1]
            packet = Packet(("t",), ("x", "y"), encode(dict(operation=op, x=x, y=y)).decode())
            check(d.packet == packet, "excess context")
            body = CHANNELS["responses"].prepare("integer-double", packet)
            calls.append([d.key, sha(body), len(encode(body))])
        rows.append(dict(document=row["document"], target=e["target"], address_sha=sha(address),
                         observation_sha=sha(target), basis=result["basis"], address_match=result["address"] == address,
                         cache=target["value"]["lexeme"], candidate=(e["outcome"]["proposal"] or {}).get("decimal"),
                         reader=target["reader"], cause=d.cause, local=d.local, state=result["state"], reason=result["reason"],
                         value=result.get("value"), confirmed=result["confirmed"], sent=bool(audit),
                         budget=result.get("budget"), channel=result.get("channel"),
                         paid=audit["paid"] if audit else 0))
    check(calls == raw["calls"], "physical request")
    lost, refused = raw["lost_attempt"], raw["revoked_attempt"]
    check(lost["transport"] == "unknown" and lost["paid"] == 1 and refused["paid"] is None
          and [op for op, _ in refused["steps"]] == ["arm"], "unknown or revoked")
    out.update(rows=rows, request_bytes=sum(c[2] for c in calls),
               local=score(rows, False), hybrid=score(rows, True))
    verify(out)
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summarize", type=Path)
    args = parser.parse_args()
    if args.summarize:
        print(json.dumps(summarize(args.summarize), indent=2))
    else:
        verify(json.loads((OUT/"hybrid.json").read_bytes()))
        ref_path = OUT.parent / "capacity/regression.json"
        if ref_path.is_file():
            reference = json.loads(ref_path.read_bytes())[-1]
        else:
            reference = json.loads(BASELINE.read_bytes())["regression"]
        before, after = json.loads((OUT/"regression.json").read_bytes())
        check(before["report_sha256"] != after["report_sha256"], "same run")
        for run in (before, after):
            check(all(run[k] == v for k, v in reference.items() if k not in ("report_sha256", "passes")),
                  "regression")
        print("PASS hybrid/13, 12 targets, 2 proposals, 8 remaining, regression")
