"""Repository regression corpus. Only import needs an explicit source checkout."""
import argparse
from collections import Counter
import gzip
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from typing import TypedDict

from adapters.wire import encode, require as check, sha

ROOT = Path(__file__).resolve().parents[2]
CORPUS = ROOT / "corpus"
ARCHIVE = CORPUS / "archive"
UNPACKED = CORPUS / "unpacked"
RUNS = CORPUS / "runs"
EXTRA_SHA = "0ce0f8eab7c08aeec7d5de5c4b278ed6e38e5160d352250d835dce21e9e95de4"
COMMIT = "c53d184c42328c2a0548008759ef99ba872770f5"
MANIFESTS = {
    "common": "dcb3df83a7b770d7ddbe4290c0b4ac7c59ef49e84b0268868cecb2002546cc02",
    "estimates": "6e36a31e16a61d4ff9ec2a3a75e7d570d1a9396b116768726abc3eba6885ae6f",
}
VERSION = "361e940ff194264d99412def569c275718ff1994f89fded2d6a9e2decbf67df7"
TOPICS = "acts archives contracts drawings mixed_packages schedules specifications technical_specs".split()
MIB = 1024**2


class _Profile(TypedDict):
    name: str
    source: int
    packed: int
    expanded: int
    entries: int
    depth: int
    sender: int


PROFILE: _Profile = {
    "name": "local-regression/1",
    "source": 16 * MIB,
    "packed": 16 * MIB,
    "expanded": 16 * MIB,
    "entries": 256,
    "depth": 4,
    "sender": 2 * MIB,
}


def unpack(data):
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
        raw = stream.read(PROFILE["source"] + 1)
    check(len(raw) <= PROFILE["source"], "expanded input limit")
    return raw


def regular(base, name, directory=False):
    path = Path(name)
    check(not path.is_absolute() and ".." not in path.parts, f"unsafe path {name}")
    current = base
    for part in path.parts:
        current /= part
        check(not current.is_symlink(), f"symlink {current}")
    check(current.is_dir() if directory else current.is_file(), f"missing or wrong type {current}")
    return current


def bounded(path, limit):
    with path.open("rb") as f:
        data = f.read(limit + 1)
    check(len(data) <= limit, f"oversize {path}")
    return data


def supplements(root, local):
    """Keep auxiliary labels and conversion samples out of the frozen study."""
    files, samples = {}, []
    judge = root / "evaluator" if local else root
    names = ["common/legacy-landmarks.json", "common/legacy-profile.json"]
    for path in sorted(regular(judge, "estimates/gold", True).iterdir()):
        if path.name.endswith((".profile.json", ".screening.json")):
            names.append(str(path.relative_to(judge)))
    for name in names:
        data = bounded(regular(judge, name), 8*MIB)
        json.loads(data)
        files["evaluator/" + name] = data
    directory = regular(root, "inputs/samples" if local else "estimates/samples", True)
    for path in sorted(directory.iterdir()):
        data = bounded(regular(directory, path.name), PROFILE["packed"])
        if local:
            check(path.suffix == ".gz", f"unpacked sample {path}")
            name, raw = path.stem, unpack(data)
        else:
            name, raw = path.name, data
            data = gzip.compress(raw, compresslevel=9, mtime=0)
        files["inputs/samples/" + name + ".gz"] = data
        samples.append(dict(path=name, bytes=len(raw), sha=sha(raw)))
    extra = dict(samples=samples, labels={k: sha(v) for k, v in files.items()
                                        if k.startswith("evaluator/")})
    digest = sha(encode(extra))
    check(digest == EXTRA_SHA, f"unexpected supplemental inventory {digest}")
    files["extras.json"] = encode(extra)
    return files


def scan(root, local=False, strict=False):
    """Same reconciliation for checkout, staging, published copy and offline re-import."""
    check(not root.is_symlink(), f"unsafe corpus {root}")
    sources = regular(root, "inputs", True) if local else root
    judge = regular(root, "evaluator", True) if local else root
    files, rows, manifests = {}, [], {}

    def metadata(name):
        key = "evaluator/" + name
        check(key not in files, f"duplicate metadata {key}")
        files[key] = bounded(regular(judge, name), 8*MIB)
        return json.loads(files[key])

    for group, digest in MANIFESTS.items():
        name = f"{group}/manifest.json"
        manifests[group] = metadata(name)
        check(sha(files["evaluator/" + name]) == digest, f"manifest SHA {group}")
    common, estimates = manifests.values()
    check(common["rights"] == common["origin"] == "synthetic" and common["include"] == {
        "manifest": "estimates/manifest.json", "splits": "estimates/eval-splits.json",
        "rights": "existing_corpus_only"}, "local regression rights or include changed")

    for group, manifest in manifests.items():
        pool: dict[tuple[str, int], str] = {}
        for path in sorted(regular(sources, f"{group}/sources", True).iterdir()):
            rel = str(path.relative_to(sources))
            check(path.suffix == ".gz" and not path.name.startswith("."), f"extra {rel}")
            packed = bounded(regular(sources, rel), PROFILE["packed"])
            try:
                raw = unpack(packed)
            except Exception as exc:
                raise ValueError(f"gzip {rel}: {exc}") from exc
            key = sha(raw), len(raw)
            check(key not in pool, f"ambiguous gzip {rel} {pool.get(key)}")
            pool[key] = rel
            files["inputs/" + rel] = packed
        for item in manifest["fixtures"]:
            code = item["code"]
            key = item["sha256"], item["size_bytes"]
            check(key in pool, f"missing or mismatched SHA/bytes {code}")
            rel = pool.pop(key)
            if group == "common":
                check(rel == "common/" + item["source_path"], f"path mismatch {code}")
            packed = files["inputs/" + rel]
            rows.append(dict(group=group, code=code, path=rel, format=item["source_format"],
                             family=item.get("family", item.get("cluster_id")),
                             rights=common["rights"] if group == "common" else common["include"]["rights"],
                             scope="local-regression", state="verified", sha=key[0], bytes=key[1],
                             gzip_sha=sha(packed), gzip_bytes=len(packed)))
        check(not pool, f"extra sources {list(pool.values())}")
    families = {r["code"]: r["family"] for r in rows}
    check(len(families) == len({r["sha"] for r in rows}) == len(rows) == 71, "identity collision")
    links = set()
    for item in common["fixtures"] + common["overlays"]:
        code = item["code"]
        for name in ["common/" + item["gold"], *item["analyses"]]:
            label = metadata(name)
            check(label["id"] == code and label["family"] == item["family"] == families[code],
                  f"broken link {name}")
        links.update(item["analyses"])
    actual = {str(p.relative_to(judge)) for topic in TOPICS
              for p in regular(judge, topic, True).iterdir()}
    check(actual == links and len(links) == 35, f"topic missing/extra {actual ^ links}")
    packages = metadata("common/packages.json")
    for package in packages:
        for member in package["sources"]:
            check(families[member["code"]] == package["family"], "package family")
    splits = metadata("common/splits.json")
    check(Counter((fam, code) for fam, s in splits.items() for code in s["members"]) ==
          Counter((f["family"], f["code"]) for f in common["fixtures"]), "common split")
    split = metadata("estimates/eval-splits.json")
    labeled = []
    for item in estimates["fixtures"]:
        if item["gold_path"]:
            gold_path = Path(item["gold_path"]).relative_to("resources/corpus/estimates/gold")
            gold = metadata("estimates/gold/" + str(gold_path))["estimates"]
            check(len(gold) == item["expected_estimates"] and
                  sum(len(g["rows"]) for g in gold) == item["expected_rows"], "gold shape")
            labeled.append(item["code"])
    check(len(labeled) == 32 and Counter(split["tune"] + split["holdout"]) == Counter(labeled)
          and set(split["hard"]) <= set(split["holdout"]), "estimate split")
    check(not {families[c] for c in split["tune"]} & {families[c] for c in split["holdout"]},
          "family overlap")
    index = dict(schema="corpus/1", origin=COMMIT, manifests=MANIFESTS, profile=PROFILE,
                 rows=rows, topics=len(links), overlays=len(common["overlays"]),
                 labels=len(labeled), files={k: sha(v) for k, v in files.items()})
    files["index.json"] = encode(index)
    version = sha(files["index.json"])
    check(version == VERSION, f"unexpected inventory {version}")
    files.update(supplements(root, local))
    if local:
        for name in ("index.json", "extras.json"):
            check(regular(root, name).read_bytes() == files[name], f"{name} mismatch")
        expected = set(files) | {str(p) for k in files for p in Path(k).parents}
        for path in [root, *root.rglob("*")]:
            info = path.lstat()
            check(str(path.relative_to(root)) in expected and not path.is_symlink(),
                  f"extra or unsafe {path}")
            if strict:
                check(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) ==
                      (0o700 if path.is_dir() else 0o400), f"unsafe {path}")
    return index, files


def sync(directory):
    fd = os.open(directory, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(base, files, strict=False):
    dest = base / "archive"
    if dest.exists() or dest.is_symlink():
        check(not dest.is_symlink(), "destination symlink")
        scan(dest, True, strict)
        return "unchanged"
    check(shutil.disk_usage(base).free >= sum(map(len, files.values())) + 16*MIB, "free space")
    with tempfile.TemporaryDirectory(dir=base, prefix=".tmp-") as tmp:
        stage = Path(tmp)
        for name, data in files.items():
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as f:
                f.write(data)
                f.flush()
                os.fchmod(f.fileno(), 0o400)
                os.fsync(f.fileno())
        scan(stage, True, True)
        for directory in sorted({p for p in stage.rglob("*") if p.is_dir()}, reverse=True):
            sync(directory)
        sync(stage)
        stage.rename(dest)
        sync(base)
    return "published"


def private(path):
    check(path.resolve() == path and path.parent == CORPUS, "unsafe corpus root")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    check(path.stat().st_uid == os.getuid() and stat.S_IMODE(path.stat().st_mode) == 0o700,
          f"private directory required: {path}")


def documents(index):
    for row in index["rows"]:
        yield dict(row, file=f'{row["group"]}/{row["code"]}.{row["format"]}')


def prepare(archive=ARCHIVE, destination=UNPACKED):
    """Materialize only authenticated inputs. No gold or split required for reading."""
    check(archive.resolve() == archive, "unsafe archive root")
    raw_index = regular(archive, "index.json").read_bytes()
    extra = regular(archive, "extras.json").read_bytes()
    check(sha(raw_index) == VERSION and sha(extra) == EXTRA_SHA, "index mismatch")
    inputs = regular(archive, "inputs", True)
    rows = list(documents(json.loads(raw_index)))
    for sample in json.loads(extra)["samples"]:
        name = "samples/" + sample["path"]
        rows.append(dict(sample, path=name + ".gz", file=name))
    private(destination)
    expected = {r["file"] for r in rows}
    expected.update(str(Path(name).parent) for name in list(expected))
    for path in destination.rglob("*"):
        check(str(path.relative_to(destination)) in expected and not path.is_symlink(),
              f"extra or unsafe {path}")
    for row in rows:
        path = regular(inputs, row["path"])
        packed = bounded(path, PROFILE["packed"])
        if "gzip_sha" in row:
            check(sha(packed) == row["gzip_sha"] and len(packed) == row["gzip_bytes"],
                  f"pack mismatch {path}")
        else:
            # Auxiliary gzip may differ by compressor. Only the original bytes are pinned.
            raw = unpack(packed)
            check(len(raw) == row["bytes"] and sha(raw) == row["sha"], f"sample mismatch {path}")
        target = destination / row["file"]
        target.parent.mkdir(mode=0o700, exist_ok=True)
        if target.exists():
            check(target.is_file() and target.stat().st_uid == os.getuid(), f"unsafe {target}")
            if (stat.S_IMODE(target.stat().st_mode) == 0o400
                    and target.stat().st_size == row["bytes"]
                    and sha(target.read_bytes()) == row["sha"]):
                continue
        data = unpack(packed) if "gzip_sha" in row else raw
        check(len(data) == row["bytes"] and sha(data) == row["sha"], f"raw mismatch {path}")
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".tmp-") as tmp:
            staged = Path(tmp) / "input"
            staged.write_bytes(data)
            staged.chmod(0o400)
            check(staged.read_bytes() == data, f"readback {path}")
            staged.replace(target)
    return destination


def summary(index, files):
    rows = index["rows"]
    return dict(version=VERSION, counts=Counter(r["group"] for r in rows),
                formats=Counter(r["format"] for r in rows), families=len({r["family"] for r in rows}),
                topics=index["topics"], overlays=index["overlays"], labels=index["labels"],
                raw=sum(r["bytes"] for r in rows), gzip=sum(r["gzip_bytes"] for r in rows),
                stored=sum(len(files[k]) for k in index["files"]) + len(files["index.json"]))


def checkout():
    """Optional read-only comparison. Never discover a sibling working tree."""
    name = os.environ.get("FS_CORPUS_SOURCE")
    if name is None:
        return None
    path = Path(name)
    check(path.is_absolute() and path.resolve() == path and path.is_dir(), "unsafe FS_CORPUS_SOURCE")
    return path


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["inspect", "import", "prepare", "verify", "batch"])
    parser.add_argument("--project", default=os.environ.get("COMPOSE_PROJECT_NAME", "unidock-local"))
    parser.add_argument("--out", type=Path, default=ROOT / "target/batch")
    parser.add_argument("--defer-pdf", action="store_true", help="offer experimental PDFs last, smallest first")
    args = parser.parse_args()
    action = args.action
    if action == "prepare":
        print(prepare())
        return
    if action == "batch":
        from ops.batch import run_batch
        index, _ = scan(ARCHIVE, True)
        root = prepare()
        corpus_map = {r["file"]: r for r in documents(index)}
        raise SystemExit(run_batch(root, args.project, args.out, corpus=corpus_map, defer_pdf=args.defer_pdf))
    if action == "verify":
        from benchmarks.corpus.run import offline
        offline()
        return
    if action == "import":
        source = checkout()
        if source is None:
            parser.error("import requires FS_CORPUS_SOURCE pointing to the pinned corpus directory")
        check(subprocess.check_output(
            ["git", "-C", source, "rev-parse", "HEAD"], text=True).strip() == COMMIT, "source checkout")
        index, files = scan(source)
        check(CORPUS.resolve() == CORPUS, "unsafe corpus root")
        CORPUS.mkdir(exist_ok=True)
        print(publish(CORPUS, files), ARCHIVE)
    else:
        index, files = scan(ARCHIVE, True)
        for row in index["rows"]:
            print(json.dumps(row, sort_keys=True))
    print(json.dumps(summary(index, files), sort_keys=True))


if __name__ == "__main__":
    main()
