"""Admission, routing, impact and rollback checks independent of measured quality."""

import shutil
from io import BytesIO

from PIL import Image

from experiments.learning.pricing import price
from adapters.wire import encode, require, sha
from tests.migration.recovery import Witness, unavailable
from tools.learning.registry import Registry
from tools.learning.selection import Authority, partition
from tools.learning.store import publish

from .benchmark import execute_batch
from .synthetic import source


def exercise(root, examples, registry, models):
    a = examples.authority
    checks = []

    def fails(reason, fn):
        checks.append(unavailable(reason, fn))

    def fresh(address, placement="local"):
        return {
            "memory_mib": 256,
            "cpu_ms": 5000,
            "usd8": 0,
            "allow": [sha(address)],
            "placement": placement,
            "remote_grant": True,
            "online": True,
        }

    page = Image.new("RGB", (256, 224), "white")
    for index in range(2):
        page.paste(Image.open(BytesIO(examples.probe[index]["raw"])), (0, 112 * index))
    b, original = source(page, (6, 20, 250, 89), "synthetic-08-noto", "first")
    adjacent, _ = source(page, (6, 132, 250, 201), "synthetic-08-noto", "second")
    publish(examples.root, b["original"], {"page.png": original})
    require(
        b["rev"] == adjacent["rev"] and b["crop_sha"] != adjacent["crop_sha"],
        "two regions",
    )
    policy = {
        ("operation", "read"): models["e05"],
        ("document", "read", b["rev"]): models["best"],
        ("region", "read", sha(b)): models["numbers"],
        ("operation", "comma"): models["litert"],
    }

    def choose(op="read", address=b, **changes):
        return registry.choose(policy, op, address, {**fresh(address), **changes})

    before, files = choose()
    require(
        before["reason"] == "region"
        and choose(address=adjacent)[0]["reason"] == "document",
        "priority",
    )
    require(
        choose(address=examples.probe[1]["address"])[0]["reason"] == "operation",
        "default",
    )
    fails("offline", lambda: choose(online=False, placement="worker"))
    fails("placement", lambda: choose(placement="worker", remote_grant=False))
    fails("access", lambda: choose(allow=[]))
    fails("limit", lambda: choose(memory_mib=1))
    fails("no route", lambda: choose("missing"))
    policy[("operation", "locate")] = models["numbers"]
    fails("incompatible operation", lambda: choose("locate"))
    del policy[("operation", "locate")]
    # Paired IPC double with only the allowed crop and selected weights, no network mount.
    packet = publish(
        root / "probe", "worker", {b["original"] + ".png": examples.resolve(b)}
    )
    sibling, weights = choose(address=adjacent)
    other = publish(
        root / "probe",
        "other",
        {adjacent["original"] + ".png": examples.resolve(adjacent)},
    )
    secondary, _ = execute_batch(root, "line", weights, other, "second-region")
    worker, files = choose(placement="worker")
    output, metrics = execute_batch(root, "line", files, packet, "worker")
    local, local_cost = execute_batch(root, "line", files, packet, "here")
    require(output == local and worker["method"] == before["method"], "worker")
    publish(
        root, "prior", {"record.json": encode({"decision": before, "value": output})}
    )
    # Never damage the original, even where it is only a trial version.
    version = models["numbers"]
    mirror = Registry(root / "damaged", a, registry.datasets)
    for v in [version, models["best"]]:
        shutil.copytree(v.path(registry.root), v.path(mirror.root))
    copy = version.path(mirror.root) / "reader.traineddata"
    copy.chmod(0o600)
    with copy.open("r+b") as f:
        f.write(b"bad")
    fails("artifact integrity", lambda: mirror.resolve(version))
    registry.disabled.add(models["litert"])
    fails("disabled", lambda: choose("comma"))
    require(choose()[0] == before, "cross-branch")
    registry.disabled.clear()
    comma = choose("comma")[0]
    registry.disabled.add(version)
    fails("disabled", choose)
    require(choose("comma")[0] == comma, "cross-branch")
    registry.disabled.clear()
    subject = next(r for r in a.records.values() if r["purpose"] == "agelto")
    first = subject["target"]
    key = next(
        i
        for i, r in a.records.items()
        if r["target"] == first and r["purpose"] == "general"
    )
    require(
        subject["label"] == price(a.records[key]["label"], 1000)
        and subject["label"] != price(a.records[key]["label"], 1),
        "host",
    )
    tech = "tesseract-numbers"
    grant = a.check(key, "general", tech, set())

    def check():
        return a.check(key, "general", tech, a.revoked())

    fails("permission", lambda: a.check(key, "general", "unknown", set()))
    permission = a.permissions[grant]
    a.permissions[grant] = dict(permission, expires=0)
    fails("expired or revoked", check)
    a.permissions[grant] = permission
    record = a.records[key]
    a.records[key] = dict(record, state="proposed")
    fails("unverified", check)
    a.records[key] = record
    for cohort in ["evaluation", "regression", "unknown"]:
        fails(
            "family overlap",
            lambda cohort=cohort: partition(
                {
                    **a.origins,
                    "sibling": {
                        "cohort": cohort,
                        "split": "reserved",
                        "family": record["family"],
                    },
                }
            ),
        )
    note = subject["basis"][1]["original"]
    missing = Authority(
        a.records, a.permissions, a.origins, a.journal, root / "missing"
    )
    fails("missing basis", lambda: missing.check(key, "general", tech, set()))
    a.denied.add(note)
    domain = next(
        folder for folder in registry.datasets.values() if folder.parent.name == "scale"
    )
    fails("access", lambda: a.open(domain))
    require(check() == grant, "independent label")
    a.denied.clear()
    a.denied.add(first["original"])
    fails("access", lambda: registry.resolve(version))
    a.denied.clear()
    require(
        examples.resolve(first)
        == (
            registry.datasets[registry.resolve(version)[0]["run"]["dataset"]]
            / (key + ".png")
        ).read_bytes(),
        "restore",
    )
    # Restore the prior selector view while keeping the independent revocation journal.
    old = root / "stale-revocations"
    shutil.copyfile(a.journal.path, old)
    stale = Authority(
        a.records.copy(), a.permissions.copy(), a.origins.copy(), a.journal, a.originals
    )
    a.journal.append("grant.revoked", grant, {"scope": [tech, key]})
    fails(
        "stale journal", lambda: Witness.attach(old, a.journal.heads, a.journal.space)
    )
    stale.journal = Witness.attach(a.journal.path, a.journal.heads, a.journal.space)
    updated, excluded = a.export(root / "datasets", "general", tech, examples.resolve)
    require(
        excluded["expired or revoked"] == 1
        and all(r["issue"] != key for r in a.open(updated)["rows"]),
        "future selection",
    )
    impact = registry.impacted(grant, models)
    require(
        impact == ["integer", "numbers"]
        and before["method"] in [vars(models[k]) for k in impact],
        "incomplete impact",
    )
    fails("expired or revoked", choose)
    fails("expired or revoked", lambda: registry.resolve(models["integer"]))
    fails(
        "expired or revoked",
        lambda: stale.open(
            next(p for p in registry.datasets.values() if p.parent.name == tech)
        ),
    )
    policy[("region", "read", sha(b))] = models["best"]
    rolled, _ = choose()
    require(
        rolled["method"] == vars(models["best"])
        and choose("comma")[0]["method"] == comma["method"],
        "rollback",
    )
    require(
        (root / "prior" / "record.json").read_bytes()
        == encode({"decision": before, "value": output}),
        "prior",
    )
    comma_grant = a.check(key, "general", "keras-comma", a.revoked())
    a.journal.append(
        "grant.revoked",
        comma_grant,
        {"scope": ["keras-comma", key]},
    )
    comma_impact = registry.impacted(comma_grant, models)
    require(comma_impact == ["keras", "litert"], "incomplete impact")
    for name in comma_impact:
        fails("expired or revoked", lambda name=name: registry.resolve(models[name]))
    require(choose()[0] == rolled, "base unavailable")
    return {
        "denials": checks,
        "regions": [sha([before, output]), sha([sibling, secondary])],
        "after_revoke_dataset": updated.name,
        "after_revoke_excluded": excluded,
        "placement": "isolated local IPC double",
        "worker": metrics,
        "local": local_cost,
        "revoked_dependencies": [impact, comma_impact],
        "before": before["profile"],
        "after": rolled["profile"],
        "unchanged_address": sha(b),
        "impacted_observation": sha([before, output]),
        "auto_repair": False,
    }
