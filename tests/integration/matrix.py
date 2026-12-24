"""Deterministic D15 implementation test. No closed data, model or external transport."""

import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

import jsonschema

from adapters.host.evaluation import score
from adapters.providers.protocol import CHANNELS, encode, sha, strict
from tools.eval.report import markdown, report
from tools.eval.study import POLICY, ROOT, collect, plan, rescore, schedule

SCHEMA = jsonschema.Draft202012Validator(
    strict((ROOT / "adapters/host/evaluation-v1.json").read_bytes())
)


def routes():
    for track in POLICY["tracks"]:
        for name in [
            "M1",
            "M2",
            "M2-small",
            *[f"{m}-{c}" for c in CHANNELS for m in ("M3", "M4")],
        ]:
            yield dict(
                id=f"{track}/{name}",
                track=track,
                mode=name[:2],
                model=name[3:] or name,
                provider=name.split("-", 1)[-1],
                account="synthetic",
                effort="control",
                version="mock/1",
                placement="cpu",
                tools=[],
                prompt=sha("read/1"),
                rules=sha("synthetic/1"),
                fallback=False,
            )


def fixtures():
    inputs = {}
    inventory = []
    gold = {}
    for stratum, quota in POLICY["strata"].items():
        for _ in range(quota):
            n = len(inputs)
            original = {"serial": n, "lines": [str(n), str(n + 1)] if n % 17 else []}
            source = sha(original)
            packet = dict(
                source=source,
                content=original,
                targets=list(range(len(original["lines"]))),
                context=["header"],
            )
            inputs[source] = dict(
                packet=packet, document=dict(source=source, content=original)
            )
            rows = [
                dict(
                    estimate="001",
                    address=f"A{i}",
                    number=str(i),
                    name="Материал",
                    geometry=[i, 0, i + 1, 1],
                    source=source,
                    lexeme=str(n + i),
                    value=str(n + i),
                    unit="т",
                    scale="1",
                    basis=["header"],
                    formula=None,
                    state="present",
                    confirmed=False,
                )
                for i in range(2 if n % 17 else 0)
            ]
            if n == 4:
                rows[0]["state"] = "illegible"
            gold[source] = None if n == 8 else rows
            inventory.append(
                dict(
                    family=sha(["family", n]),
                    template=sha(["template", n]),
                    sha=source,
                    packet=sha(packet),
                    document=sha(inputs[source]["document"]),
                    stratum=stratum,
                    size=len(encode(original)),
                    cohort="synthetic",
                    allowed=n != 5,
                )
            )
    return inventory, inputs, gold


class Simulator:
    def __init__(self):
        self.keys = set()

    def __call__(self, key, packet, route):
        assert key not in self.keys
        self.keys.add(key)
        result = subprocess.run(
            [
                "bwrap",
                "--unshare-all",
                "--die-with-parent",
                "--new-session",
                "--ro-bind",
                "/usr",
                "/usr",
                "--symlink",
                "usr/lib",
                "lib",
                "--symlink",
                "usr/lib64",
                "lib64",
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--tmpfs",
                "/home",
                "--ro-bind",
                ROOT / "adapters/wire.py",
                "/wire.py",
                "--ro-bind",
                Path(__file__).with_name("runner.py"),
                "/runner.py",
                "--chdir",
                "/home",
                "/usr/bin/python3",
                "-B",
                "-E",
                "-S",
                "/runner.py",
            ],
            input=encode(dict(key=key, packet=packet, route=route)),
            stdout=subprocess.PIPE,
            timeout=4,
            env={"HOME": "/home", "PATH": "/usr/bin"},
            check=True,
        )
        return strict(result.stdout)


def evaluate(slot, gold, version):
    SCHEMA.validate(slot)
    v, d = score(slot, gold, version)
    SCHEMA.validate(v)
    return v, d


def repeatability(directory, manifest, packets):
    """Separate series, never counted as additional families."""
    runner = Simulator()
    selected = set()
    stable = 0
    for original, source, route, _ in schedule(manifest):
        group = (source["stratum"], route["id"])
        if (
            group in selected
            or not source["allowed"]
            or route["id"].split("/")[1] not in POLICY["primary"]
        ):
            continue
        selected.add(group)
        packet = packets[source["sha"]][route["track"]]
        first = strict((directory / original).read_bytes())
        for rep in range(POLICY["repeatability"]["extra"]):
            key = sha([original, "repeatability", rep])
            replay = runner(key, packet, route)
            stable += int(
                all(first[k] == replay[k] for k in ("answer", "status", "identity"))
            )
            (directory / key).write_bytes(encode(replay))
    assert len(runner.keys) == stable == 64
    return dict(additional=len(runner.keys), agree=stable, groups=len(selected))


def study():
    sources, packets, gold = fixtures()
    profiles = list(routes())
    manifest = plan(sources, profiles, set())
    manifest.update(
        gold_sha=sha(gold),
        runner=sha(
            [
                sha((ROOT / name).read_bytes())
                for name in (
                    "tests/integration/matrix.py",
                    "tests/integration/runner.py",
                    "adapters/wire.py",
                    "tools/eval/study.py",
                    "tools/eval/report.py",
                )
            ]
        ),
        scorer=sha((ROOT / "adapters/host/evaluation.py").read_bytes()),
        algorithm="literal/1",
    )
    return manifest, sources, profiles, packets, gold


def main(directory):
    manifest, sources, profiles, packets, gold = study()
    for field in ("family", "template", "sha"):
        try:
            plan(sources, profiles, {sources[0][field]})
        except ValueError:
            continue
        raise AssertionError(field)
    runner = Simulator()
    collect(directory, manifest, packets, runner)
    count = len(runner.keys)
    collect(directory, manifest, packets, runner)
    assert count == len(runner.keys) == 59 * len(profiles)
    repeat = repeatability(directory, manifest, packets)
    results = []
    for version in ["literal/1", "decimal/1"]:
        scoring, rows = rescore(directory, manifest, gold, version, evaluate)
        assert len(rows) == 60 * len(profiles) and count == len(runner.keys)
        results.append((scoring, rows))
    assert sum(r["result"]["exact"] for r in results[1][1]) > sum(
        r["result"]["exact"] for r in results[0][1]
    )
    summary = report(results[0][1])
    assert len(summary["routes"]) == 34
    assert all(
        r["winner"] is None and "false_confirmation" in r["stops"]
        for r in summary["primary"].values()
    )
    assert all(r["assigned"] == 60 for r in summary["routes"].values())
    bundle = dict(
        study=sha(manifest),
        slots=len(rows),
        invoked=count,
        repeatability=repeat,
        rescored_exact={
            name: sum(r["result"]["exact"] for r in results[1][1] if r["route"] == name)
            for name in summary["routes"]
        },
        rescore_calls=0,
        true_spend_usd8=0,
        external=0,
        versions=[a for a, _ in results],
        **summary,
    )
    (directory / "summary.json").write_bytes(encode(bundle) + b"\n")
    (directory / "matrix.md").write_text(markdown(summary))
    print(
        "synthetic",
        len(sources),
        "families",
        len(profiles),
        "routes",
        len(rows),
        "slots",
        count,
        "mock runs; rescored without calls",
        Counter(r["status"] for r in rows),
    )
    print("blind scoring", bundle["study"], summary["primary"])
    from .postgres import reconcile

    reconcile(directory, manifest, results, gold)
    key = next(schedule(manifest))[0]
    (directory / key).write_bytes(b"{}")
    try:
        rescore(directory, manifest, gold, "tampered", evaluate)
    except ValueError as e:
        assert str(e) == "seal"
    else:
        raise AssertionError("unsealed")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("use Python without -O")
    with tempfile.TemporaryDirectory(dir=ROOT / "target") as tmp:
        folder = Path(tmp)
        main(folder)
        for filename in ["summary.json", "matrix.md"]:
            path = ROOT / "reports/07" / filename
            expected = path.read_bytes()
            if filename == "summary.json":
                # Study identity includes this script. Preserve the frozen 07 output
                # and require byte equality after the one recorded substitution.
                change = strict((ROOT / "reports/16/eval.json").read_bytes())
                assert strict(expected)["study"] == change["before"]
                expected = expected.replace(change["before"].encode(), change["after"].encode())
            actual = (folder / filename).read_bytes()
            assert expected == actual, filename
            if "--publish" in sys.argv:
                (ROOT / "target" / filename).write_bytes(actual)
