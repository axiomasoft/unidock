"""Pinned Tesseract profiles for isolated CPU trials. No model discovery or fallback."""

import argparse
import errno
import hashlib
import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from ops.scratch import Scratch

ROOT = Path(__file__).resolve().parents[3]
WORK = Path(os.environ.get("UNIDOCK_MODELS_DIR", str(ROOT / "target/models")))
TESS = WORK / "tess/usr"
DATA = TESS / "share/tesseract-ocr/5/tessdata"
CACHE = WORK / "tesseract"
BEST = json.loads((ROOT / "engines/tesseract/best.lock").read_bytes())
LANGUAGES = ("rus", "eng")
TSV = DATA / "configs/tsv"
TSV_SHA = "59d079bb75d8b3d7c839a3564580cb559e362c93a9d70f234e421c0c3e767e04"

_VERIFIED_SHA_LOCK = threading.Lock()
_VERIFIED_SHA_BY_STAT: dict[tuple[str, int, int], str] = {}


def verify(path, expected):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Tesseract file missing or unsafe: {path}")
    st = path.stat()
    stat_key = (str(path.resolve()), st.st_mtime_ns, st.st_size)
    actual = _VERIFIED_SHA_BY_STAT.get(stat_key)
    if actual is None:
        with _VERIFIED_SHA_LOCK:
            actual = _VERIFIED_SHA_BY_STAT.get(stat_key)
            if actual is None:
                with path.open("rb") as stream:
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
                if len(_VERIFIED_SHA_BY_STAT) >= 128:
                    _VERIFIED_SHA_BY_STAT.clear()
                _VERIFIED_SHA_BY_STAT[stat_key] = actual
    if actual != expected:
        raise ValueError(f"Tesseract SHA mismatch: {path}")
    return path


@dataclass(frozen=True)
class Model:
    lang: str
    path: Path
    sha: str


@dataclass(frozen=True)
class Profile:
    name: str
    revision: str
    models: tuple[Model, ...]
    psm: int = 6

    def model(self, lang):
        for model in self.models:
            if lang == model.lang:
                return model
        raise ValueError("unregistered Tesseract language")

    def manifest(self):
        return {
            "profile": self.name,
            "revision": self.revision,
            "lineage": "tesseract-lstm",
            "psm": self.psm,
            "tsv_sha256": TSV_SHA,
            "sha256": {m.lang: m.sha for m in self.models},
        }

    def check(self):
        verify(TSV, TSV_SHA)
        for model in self.models:
            verify(model.path, model.sha)

    def mounts(self, lang):
        model = self.model(lang)
        return [
            "--ro-bind",
            verify(model.path, model.sha),
            f"/lang/{model.lang}.traineddata",
            "--ro-bind",
            verify(TSV, TSV_SHA),
            "/lang/configs/tsv",
        ]


def select(name):
    if name == "best":
        revision = BEST["revision"]
        return Profile(
            name,
            revision,
            tuple(
                Model(
                    lang,
                    CACHE / f"{lang}-general" / revision / f"{lang}.traineddata",
                    BEST["sha256"][lang],
                )
                for lang in LANGUAGES
            ),
        )
    if name == "e05":
        lock = ROOT / "engines/tesseract/control.lock"
        checksums = {WORK / path: sha for sha, path in (line.split() for line in lock.read_text().splitlines())}
        files = [DATA / f"{lang}.traineddata" for lang in LANGUAGES]
        return Profile(
            name,
            "ubuntu-4.1.0-2",
            tuple(Model(path.stem, path, checksums[path]) for path in files),
        )
    raise ValueError("FS_TESSERACT_PROFILE must be best or e05")


def fetch_best():
    profile = select("best")
    for model in profile.models:
        if model.path.exists():
            verify(model.path, model.sha)
            continue
        model.path.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://raw.githubusercontent.com/tesseract-ocr/tessdata_best/{profile.revision}/{model.path.name}"
        with Scratch() as tmp:
            part = Path(tmp) / model.path.name
            curl_bin = shutil.which("curl")
            if not curl_bin:
                raise RuntimeError("curl_unavailable")
            subprocess.run(  # noqa: S603 - pinned URL fetched with resolved curl binary and list argv
                [
                    curl_bin,
                    "-q",
                    "-fsS",
                    "--retry",
                    "2",
                    "--max-time",
                    "120",
                    "--max-filesize",
                    "33554432",
                    url,
                    "-o",
                    part,
                ],
                check=True,
            )
            verify(part, model.sha)
            part.chmod(0o400)
            try:
                os.link(part, model.path)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                sibling = model.path.with_name(f".{model.path.name}.{os.getpid()}.tmp")
                try:
                    shutil.copy2(part, sibling)
                    verify(sibling, model.sha)
                    sibling.chmod(0o400)
                    os.replace(sibling, model.path)
                finally:
                    if sibling.exists():
                        sibling.unlink()


ACTIVE = select(os.environ.get("FS_TESSERACT_PROFILE", "best"))

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true")
    if parser.parse_args().fetch and ACTIVE.name == "best":
        fetch_best()
    ACTIVE.check()
    print(json.dumps(ACTIVE.manifest(), sort_keys=True))
