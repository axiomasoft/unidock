"""Offline source escrow and drift check. No checkout, application or database."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import subprocess
import zipfile

from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[2]
PINS = ("dba6a354533b63766a97fab69075a7ae13f227ea",
        "c53d184c42328c2a0548008759ef99ba872770f5",
        "f732da0756869edbff41fe5c4ba369191d8bbe3f")
LOCAL = ROOT/".checkpoints"/"agelto-source"
REPORT = ROOT/"reports/18/agelto.json"
CORE = ("Prepare", "Intelligence", "Extraction")
SERVICES = "app/Services/Procurement/"
SOURCES = ("app/", "bootstrap/", "config/", "database/", "routes/", "scripts/", "tools/",
           "tests/", "e2e/", "docker/", ".github/")
RESOURCES = ("resources/ai/", "resources/estimates/ai/", "resources/tech_specs/ai/",
             "resources/contract_drafts/ai/", "resources/schemas/", "resources/views/",
             "resources/js/", "resources/lang/")
EXTENSIONS = {".php", ".py", ".sh", ".rs", ".toml", ".ts", ".js", ".mjs", ".sql",
              ".yml", ".yaml", ".lock", ".ini", ".hcl", ".neon"}
ROOT_FILES = {"artisan", "composer.json", "composer.lock", "package.json", "pnpm-lock.yaml",
              "phpunit.xml", "Makefile", "public/index.php", "LICENSE.md"}


def selected(name):
    if name.startswith(("app/", "tools/", "scripts/")) and name.endswith((".md", ".schema.json")):
        return True
    if name.startswith(("tests/Fixtures/ProcessCore/Documents/", "tests/Fixtures/ProcessCore/Llm/")):
        return name.endswith(".json")
    if name in {"tests/Fixtures/ProcessCore/runtime-inputs.json", "docker/private-vendors.lock.json"}:
        return True
    if name.startswith(RESOURCES):
        return Path(name).suffix in {".json", ".md", ".php", ".js"}
    if name in ROOT_FILES or name.startswith("docker-compose") and name.endswith(".yml"):
        return True
    p = Path(name)
    return (len(p.parts) == 1 or name.startswith(SOURCES)) and (
        p.suffix in EXTENSIONS or p.name in {"Dockerfile", "Dockerfile.local", "Makefile"}
        or not p.suffix and name.startswith(("scripts/", "docker/tests/")))


def git(repo, *args):
    return subprocess.check_output(["git", "--no-optional-locks", "-C", repo, *args])


def tree(repo, rev):
    files = {}
    for entry in git(repo, "ls-tree", "-rz", rev).decode().split("\0"):
        if entry:
            meta, name = entry.split("\t", 1)
            mode, _, oid = meta.split()
            files[name] = [mode, oid, selected(name) and mode in ("100644", "100755")]
    return files


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(body):
    return hashlib.sha256(body).hexdigest()


def manifest(repo, rev, files, writer=None):
    # Read committed source blobs only. No filters, working files or fixture documents.
    with subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            rows = {}
            for name, (mode, oid, include) in files.items():
                digest = None
                if include:
                    proc.stdin.write((oid + "\n").encode())
                    proc.stdin.flush()
                    ref, kind, size = proc.stdout.readline().decode().split()
                    require((ref, kind) == (oid, "blob") and int(size) <= 16 << 20, "blob")
                    body = proc.stdout.read(int(size))
                    require(len(body) == int(size) and proc.stdout.read(1) == b"\n", "short read")
                    digest = sha(body)
                    if writer:
                        writer.writestr(name, body)
                rows[name] = [mode, oid, digest]
        finally:
            proc.stdin.close()
        require(proc.wait() == 0, "cat-file")
    return json.dumps(dict(commit=rev, files=rows), sort_keys=True).encode()


def verify(path, index):
    with zipfile.ZipFile(path) as archive:
        require(archive.read("inventory.json") == index, "manifest mismatch")
        expected = {"inventory.json"}
        for name, (_, _, digest) in json.loads(index)["files"].items():
            if digest:
                expected.add(name)
                require(sha(archive.read(name)) == digest, "readback " + name)
        require(sorted(archive.namelist()) == sorted(expected), "duplicate or unexpected file")


def snapshot(repo, rev, files, save):
    path = LOCAL/(rev + ".zip")
    if save and not path.exists():
        LOCAL.mkdir(parents=True, mode=0o700, exist_ok=True)
        with Scratch() as root:
            tmp = Path(root)/"source.zip"
            with zipfile.ZipFile(tmp, "x", compression=zipfile.ZIP_DEFLATED) as archive:
                index = manifest(repo, rev, files, archive)
                archive.writestr("inventory.json", index)
            verify(tmp, index)
            tmp.chmod(0o400)
            os.link(tmp, path)
    else:
        index = manifest(repo, rev, files)
    verify(path, index)
    groups = Counter()
    for name, (_, _, included) in files.items():
        if included:
            group = name[len(SERVICES):].split("/")[0] if name.startswith(SERVICES) else name.split("/")[0]
            groups[group] += 1
    return dict(commit=rev, inventory_sha256=sha(index), tracked=len(files),
                preserved=sum(groups.values()), groups=groups)


def changes(old, new):
    delta = {p for p in old.keys() | new.keys() if old.get(p) != new.get(p)}
    return dict(added=len(delta-old.keys()), removed=len(delta-new.keys()),
                modified=len(delta & old.keys() & new.keys()),
                core=sum(p.startswith(tuple(SERVICES + c + "/" for c in CORE)) for p in delta))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path, nargs="?")
    parser.add_argument("--save", action="store_true", help="create missing private copies only")
    args = parser.parse_args()
    os.umask(0o077)
    if args.repo is None:
        require(not args.save, "specify Agelto repository")
        pins = json.loads(REPORT.read_bytes())["snapshots"]
        for rev, row in zip(PINS, pins, strict=True):
            path = LOCAL/(rev + ".zip")
            with zipfile.ZipFile(path) as archive:
                index = archive.read("inventory.json")
            require(row["commit"] == rev and sha(index) == row["inventory_sha256"], "snapshot mismatch")
            verify(path, index)
        print("PASS offline readback only. No live source comparison.")
        return
    repo = args.repo.resolve(strict=True)
    require(Path(git(repo, "rev-parse", "--show-toplevel").decode().strip()) == repo, "repository root")
    trees = [tree(repo, rev) for rev in PINS]
    data = dict(snapshots=[snapshot(repo, rev, files, args.save)
                           for rev, files in zip(PINS, trees, strict=True)],
                changes_to_last=[changes(t, trees[-1]) for t in trees[:-1]])
    if args.save and not REPORT.exists():
        REPORT.parent.mkdir(exist_ok=True)
        with REPORT.open("x") as stream:
            print(json.dumps(data, indent=2, sort_keys=True), file=stream)
    require(data == json.loads(REPORT.read_bytes()), "inventory changed")
    print("PASS readback", [r["preserved"] for r in data["snapshots"]])
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    require(head == PINS[-1], f"Agelto changed {head} {changes(trees[-1], tree(repo, head))}")
    require(not git(repo, "status", "--porcelain", "--untracked-files=all"), "dirty Agelto tree")
    print("PASS pinned source only. No deletion authorized.")


if __name__ == "__main__":
    main()
