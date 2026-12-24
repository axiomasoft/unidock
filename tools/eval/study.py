"""Frozen trials and append-only scoring. The runner receives no label or filesystem path."""

import os
import random
from collections import Counter, defaultdict
from pathlib import Path

from adapters.wire import encode, require, sha, strict

ROOT = Path(__file__).resolve().parents[2]
POLICY = strict(Path(__file__).with_name("protocol.json").read_bytes())


def plan(sources, routes, known):
    require(Counter(x["stratum"] for x in sources) == POLICY["strata"], "quota")
    for field in ("sha", "family", "template"):
        seen = set()
        for source in sources:
            value = source[field]
            require(
                value and value not in seen and value not in known, "family overlap"
            )
            seen.add(value)
    require(len({x["id"] for x in routes}) == len(routes), "duplicate routes")
    require(all(x["track"] in POLICY["tracks"] and x["model"] for x in routes), "route")
    return dict(protocol=POLICY, sources=sources, routes=routes)


def schedule(manifest):
    study = sha(manifest)
    rng = random.Random(manifest["protocol"]["seed"])
    order = list(manifest["sources"])
    rng.shuffle(order)
    routes = manifest["routes"]
    for rep in range(1, manifest["protocol"]["repetitions"] + 1):
        for n, source in enumerate(order):
            offset = n % len(routes)
            for route in routes[offset:] + routes[:offset]:
                key = sha([study, source["sha"], sha(route), rep])
                yield key, source, route, rep


def write_once(path, value):
    raw = encode(value)
    try:
        with path.open("xb") as file:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
    except FileExistsError:
        require(path.read_bytes() == raw, "conflicting replay")


def collect(directory, manifest, inputs, runner):
    require(all(x["cohort"] == "synthetic" for x in manifest["sources"]), "closed")
    require(manifest["protocol"] == POLICY, "protocol")
    write_once(directory / "study", manifest)
    rows = []
    for key, source, route, rep in schedule(manifest):
        path = directory / key
        packet = inputs[source["sha"]][route["track"]]
        require(sha(packet) == source[route["track"]], "packet")
        completion = directory / (key + ".done")
        if not path.exists():
            # Exclusive claim is independent of the answer file. Unknown is never reissued.
            claim = directory / (key + ".claim")
            try:
                with claim.open("xb") as f:
                    f.write(encode([key, sha(packet)]))
                    f.flush()
                    os.fsync(f.fileno())
                fd = os.open(directory, os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except FileExistsError:
                raise ValueError("reconcile pending slot") from None
            if source["allowed"]:
                result = runner(key, packet, route)
            else:
                result = dict(
                    status="denied", answer=None, identity=None, metrics={}, trace={}
                )
            if (
                result["status"] in ("ok", "partial")
                and result["identity"] != route["model"]
            ):
                result.update(status="invalid", identity=None, answer=None)
            require(
                result["status"] not in ("ok", "partial")
                or result["answer"] is not None,
                "answer",
            )
            write_once(
                path,
                dict(
                    key=key, source=source["sha"], route=sha(route), rep=rep, **result
                ),
            )
            write_once(completion, sha(path.read_bytes()))
        fingerprint = sha(path.read_bytes())
        require(
            completion.exists() and strict(completion.read_bytes()) == fingerprint,
            "reconcile result",
        )
        rows.append(fingerprint)
    write_once(directory / "seal", rows)


def rescore(directory, manifest, gold, version, evaluate):
    require(encode(manifest) == (directory / "study").read_bytes(), "manifest")
    slots = list(schedule(manifest))
    frozen = [sha((directory / key).read_bytes()) for key, *_ in slots]
    require(frozen == strict((directory / "seal").read_bytes()), "seal")
    require(sha(gold) == manifest["gold_sha"], "unregistered labels")
    scoring = sha([version, sha(gold), manifest["scorer"]])
    results = []
    for proof, (key, source, route, rep) in zip(frozen, slots, strict=True):
        raw = (directory / key).read_bytes()
        require(sha(raw) == proof, "changed during scoring")
        response = strict(raw)
        require(
            (response["key"], response["source"], response["route"], response["rep"])
            == (key, source["sha"], sha(route), rep),
            "slot mismatch",
        )
        blind = dict(
            v=1,
            slot=key,
            source=source["sha"],
            status=response["status"],
            answer=response["answer"],
        )
        verdict, details = evaluate(blind, gold[source["sha"]], version)
        require(verdict["slot"] == key and sha(details) == verdict["details"], "scorer")
        results.append(
            dict(
                slot=key,
                result=verdict,
                details=details,
                trace=sha(raw),
                status=blind["status"],
                metrics=response["metrics"],
                identity=response["identity"],
                source=source["sha"],
                stratum=source["stratum"],
                route=route["id"],
                rep=rep,
            )
        )
    write_once(directory / scoring, results)
    return scoring, results


def paired(rows, first, second):
    pairs = defaultdict(dict)
    for r in rows:
        if r["route"] in (first, second):
            require(r["route"] not in pairs[r["source"]], "duplicate pair")
            pairs[r["source"]][r["route"]] = r
    strata = defaultdict(list)
    stops = set()
    masked = 0
    for pair in pairs.values():
        require(len(pair) == 2, "missing pair")
        a, b = pair[first], pair[second]
        masked += int(any(r["result"]["mask"] for r in (a, b)))
        for r in (a, b):
            if r["status"] in ("unknown", "timeout", "invalid"):
                stops.add(r["status"])
            if r["result"]["critical"]:
                stops.add("false_confirmation")
            if not r["identity"] and r["status"] in ("ok", "partial"):
                stops.add("identity")
        strata[a["stratum"]].append(
            int(a["result"]["exact"]) - int(b["result"]["exact"])
        )
    delta = [v for group in strata.values() for v in group]
    require(len(delta) == sum(POLICY["strata"].values()), "families")
    rng = random.Random(POLICY["seed"])
    sims = sorted(
        sum(sum(rng.choices(group, k=len(group))) for group in strata.values())
        / len(delta)
        for _ in range(POLICY["bootstrap"])
    )
    tail = int(len(sims) * POLICY["alpha"] / 2)
    lo, hi = sims[tail], sims[-tail - 1]
    if lo <= 0 <= hi or abs(sum(delta)) / len(delta) < POLICY["minimum_gain"]:
        stops.add("tie")
    if masked and masked >= abs(sum(delta)):
        stops.add("insufficient_gold")
    return dict(
        wins=delta.count(1),
        losses=delta.count(-1),
        ties=delta.count(0),
        delta=sum(delta) / len(delta),
        ci95=[lo, hi],
        stops=sorted(stops),
        winner=None,
    )
