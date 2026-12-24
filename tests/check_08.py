"""Public aggregate checks only. Training and private report paths are never used."""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
folder = ROOT / "reports/08"


def require(ok, why):
    if not ok:
        raise ValueError(why)


def read(name):
    return json.loads((folder / name).read_bytes())


def check():
    inventory = read("imports.json")
    imports = inventory["imports"]
    require(
        len(imports) == 2 and len({run["project"] for run in imports}) == 2,
        "installations",
    )
    require(
        len({p["content"] for r in imports for p in r["metrics"]}) == 1, "observations"
    )
    require(
        inventory["verified_files"] == 245
        and inventory["unique_sha"] == 86
        and inventory["missing_in_pinned_cut"] == 0
        and inventory["excluded"]["working_catalog"]["count"] is None,
        "scope",
    )
    legacy = (folder / "legacy.txt").read_text().splitlines()
    require(
        legacy[0].endswith(imports[1]["project"])
        and legacy[1] == "same observations False"
        and "'correct': (613, 796)" in legacy[2],
        "legacy comparison",
    )
    for run in imports:
        metrics = run["metrics"]
        require(
            len(metrics) == 2
            and metrics[0]["fingerprint"] == metrics[1]["fingerprint"],
            "replay",
        )
        t = run["totals"]
        require(
            t["verified"] == 71
            and t["accepted"] == t["sealed"] == 51
            and t["correct"] == t["fields"] == 796
            and t["estimate_missing"] == 5647
            and t["confirmations"] == 0,
            "baseline",
        )
    recovery = read("recovery.json")
    require(
        recovery["age_at_cut_s"] >= 300 and recovery["capacity"]["rows"] == 2000000,
        "scale",
    )
    require(
        recovery["reverse_mismatches"] == 0
        and not recovery["grant_reopened"]
        and not recovery["physical_deletes"]
        and not recovery["production"]
        and recovery["restored_revocations"] == 2,
        "release",
    )
    require(
        recovery["mixed_stale_rejected"] == ["fs", "recipient", "both"]
        and recovery["ordered_replay"]
        == sorted(recovery["reverse_cuts"])
        == ["fs", "recipient"]
        and min(recovery["reverse_cuts"].values()) > 0
        and recovery["unknown_frozen_mock"] == 10
        and recovery["writer_generations"] == 3,
        "reverse journal",
    )
    for case in [
        "stale journal",
        "projection mismatch",
        "reconcile only",
        "wrong version",
        "lost key",
    ]:
        require(case in recovery["denials"], case)
    data = read("learning.json")
    repeat = read("repeat.json")

    def fingerprint(record):
        return hashlib.sha256(
            json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    evaluation = repeat["evaluation"]
    require(
        evaluation["primary"] == fingerprint(data)
        and evaluation["repeat"] != evaluation["primary"]
        and all(
            evaluation["same"][key]
            for key in (
                "study",
                "trace",
                "lexemes",
                "comma",
                "locations",
                "disagree",
                "confirmed",
            )
        ),
        "evaluation replay",
    )
    for engine, run in data["runs"].items():
        digest = fingerprint(run)
        require(
            repeat[engine]["same_final_parameters"]
            and repeat[engine]["first_run"] == digest,
            "training replay",
        )
    require(
        data["controls"]["revoked_dependencies"]
        == [["integer", "numbers"], ["keras", "litert"]],
        "revoked versions",
    )
    audit = read("provenance.json")
    require(
        audit["families"] == data["groups"] == {"train": 3, "validation": 1, "probe": 2}
        and audit["retained_subject_examples"] == 1
        and audit["retained_technical_examples"] == 311
        and set(audit["still_available"]).isdisjoint(audit["blocked_after_restart"])
        and sorted(audit["still_available"] + audit["blocked_after_restart"])
        == sorted(data["registry"]),
        "restart",
    )
    require(
        len(audit["impact"]) == 2
        and audit["impact"][0]["affected_prior"]
        == data["controls"]["impacted_observation"],
        "prior",
    )
    for link in audit["impact"]:
        name = link["scope"]
        require(
            link["run"] == repeat[name]["first_run"]
            and link["dataset"] == data["sets"][name]["id"]
            and link["splits"] == {"train": 288, "validation": 24}
            and all(
                v == data["registry"][tag]["version"]
                for tag, v in link["versions"].items()
            ),
            "revocation path",
        )
    for name, digest in data["frozen"].items():
        path = (
            ROOT / "tools/eval/protocol.json"
            if name == "E10"
            else ROOT / "experiments/learning" / name
        )
        # The frozen 08 scripts only changed import and resource paths.
        raw = path.read_bytes()
        if name != "E10":
            for new, old in [(b"experiments.pdf.", b"ops.pdf."), (b"tests.integration.", b"ops.integration."),
                             (b"tests.migration.", b"ops.migration."), (b"experiments/learning", b"ops/learning")]:
                raw = raw.replace(new, old)
        require(hashlib.sha256(raw).hexdigest() == digest, name)
    study = data["comparison"]
    require(
        study["admission"] == data["frozen"]["E10"]
        and not study["production"]
        and study["confirmed"] == 0,
        "admission",
    )
    require(len({s["id"] for s in data["sets"].values()}) == 3, "separate datasets")
    for engine, run in data["runs"].items():
        require(run["dataset"] == data["sets"][engine]["id"], "lineage")
        if engine == "keras-comma":
            require(len(set(run["weights"])) == 2, "keras weights")
        else:
            files = run["artifacts"]
            require(files["numbers.lstm"] != files["numbers-out.lstm"], "lstm weights")
    require(study["lite_error"] < 1e-4 and study["agent"]["external"] == 0, "runtime")
    require(
        study["agent"]["model"] is None
        and study["agent"]["paid_usd8"] == 0
        and not data["controls"]["auto_repair"],
        "no live agent",
    )
    require(study["comma"]["keras"] == study["comma"]["litert"], "export decisions")
    for label, counts in study["locations"].items():
        require(
            counts["hits"] + counts["missing"] + counts["wrong"]
            == counts["assigned"]
            == study["pages"],
            label,
        )
    for tag in ("lexemes", "comma"):
        for method, groups in study[tag].items():
            for counts in groups.values():
                require(
                    sum(counts[k] for k in ("whole", "wrong", "gap", "unsafe"))
                    == counts["assigned"],
                    method,
                )
            require(groups["all"]["assigned"] == study["pages"] == 48, method)
    require(study["lexemes"]["shared-miss"]["all"]["whole"] == 0, "common miss")
    for route in [
        "expired or revoked",
        "offline",
        "artifact integrity",
        "stale journal",
        "family overlap",
        "access",
        "limit",
    ]:
        require(route in data["controls"]["denials"], route)
    print(
        "08: two imports, PITR, rollback, scoped synthetic trials, production disabled"
    )


if __name__ == "__main__":
    check()
