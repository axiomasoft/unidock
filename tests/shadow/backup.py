"""Cold transfer with both writers stopped. The normal online restore requires a live source."""

import json

from ops.volumes import OWNERS, compose, digest, docker, fresh, images, utility

from adapters.wire import encode, require
from tests.migration.recovery import durable


def freeze(project, path):
    path.mkdir(mode=0o700)
    compose(project, "exec", "-T", "app", "/fasynthes", "ready")
    ids = images()
    for service, image in zip(("app", "db"), ids, strict=True):
        cid = compose(project, "ps", "-q", service, capture_output=True, text=True).stdout.strip()
        actual = docker("inspect", "-f", "{{.Image}}", cid, capture_output=True, text=True)
        require(actual.stdout.strip() == image, "image tag changed")
    # Do not restart on success or failure. Only the supervisor can admit a writer.
    compose(project, "stop", "app", "policy", "db")
    sums = {}
    for name in OWNERS:
        archive = path / (name + ".tar")
        with archive.open("xb") as stream:
            utility(project, name, "tar", "-C", "/store", "-cf", "-", ".", stdout=stream)
        sums[name] = digest(archive)
    durable(path / "manifest.json", encode({"source": project, "images": ids, "sums": sums}))


def validate_backup(path):
    manifest = json.loads((path / "manifest.json").read_bytes())
    require(manifest["images"] == images(), "restore images")
    require(set(manifest["sums"]) == set(OWNERS), "volume set")
    for name, expected in manifest["sums"].items():
        require(digest(path / (name + ".tar")) == expected, "backup checksum")
    return manifest


def unpack_volumes(project, path, check_source):
    fresh(project)
    check_source(validate_backup(path))
    compose(project, "create")
    for name in OWNERS:
        with (path / (name + ".tar")).open("rb") as stream:
            utility(
                project,
                name,
                "tar",
                "-C",
                "/store",
                "--keep-old-files",
                "--no-same-owner",
                "-xpf",
                "-",
                write=True,
                stdin=stream,
            )
