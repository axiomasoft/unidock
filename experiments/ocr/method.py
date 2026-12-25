"""Small offline Tesseract bundle for the synthetic raster trial only."""
from contextlib import contextmanager
import math
from pathlib import Path
import subprocess
import tempfile

from adapters.ocr.engines.tess_profile import ROOT, TSV, TSV_SHA, WORK, select
from adapters.wire import require, sha

OCR = ROOT / "adapters/ocr"
LANG = "rus"
LIMITS = dict(pixels=40000, regions=8, address_mib=256, file_bytes=1048576,
              wall_s=35, cpu_s=30, threads=1, gpu=False, usd8=0)
LOCK = ROOT / "engines/tesseract/control.lock"
RUNTIME = {Path(path).name: (WORK/path, digest) for digest, path in
           (line.split() for line in LOCK.read_text().splitlines())
           if path.startswith(("tess/usr/bin/", "tess/usr/lib/"))}


def adapter_hash():
    return sha({p.name: sha(p.read_bytes()) for p in
                (Path(__file__), OCR/"worker.py", OCR/"geometry.py", OCR/"tess_profile.py")})


ADAPTER = adapter_hash()


def method(name):
    require(name in ("e05", "best"), "version_unavailable")
    profile = select(name)
    return dict(handler="tesseract/5.3.4", rules="page-crop/1", schema="ocr-trial/1",
                runtime={k: v[1] for k, v in RUNTIME.items()}, profile=profile.manifest(),
                adapter=ADAPTER, operation="read", dpi=300,
                language=LANG, input="RGB8", output="tsv", placement="local", limits=LIMITS.copy())


def checked(path, expected, kind):
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError(kind + "_unavailable")
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(kind + "_unavailable") from exc
    require(sha(raw) == expected, kind + "_changed")
    return raw


def bundle_files(spec):
    require(adapter_hash() == ADAPTER, "adapter_changed")
    name = spec["profile"]["profile"]
    require(spec == method(name), "incompatible_method")
    profile = select(name)
    files = {}
    for key, (path, digest) in RUNTIME.items():
        # Ubuntu ships soname symlinks. Pin the exact bytes under the soname.
        actual = path.resolve()
        require(actual.parent == path.parent, "runtime_changed")
        files[key] = checked(actual, digest, "runtime")
    files["lang/configs/tsv"] = checked(TSV, TSV_SHA, "config")
    for model in profile.models:
        raw = checked(model.path, model.sha, "weights")
        if model.lang == LANG:
            files["lang/"+LANG+".traineddata"] = raw
    return files


@contextmanager
def stage(spec):
    # Replacing a source path after verification cannot change the mounted bytes.
    files = bundle_files(spec)
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        folder = Path(tmp)
        for key, raw in files.items():
            dest = folder / key
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
            dest.chmod(0o500 if key == "tesseract" else 0o400)
        yield folder


def target(page, cell, rect):
    from adapters.ocr.layout.geometry import corners, polygon

    x, y, r, b = rect
    require(all(type(i) is int for i in rect) and 0 <= x < r <= page.width
            and 0 <= y < b <= page.height, "region")
    require((r-x)*(b-y) <= LIMITS["pixels"], "pixel_limit")
    transform = dict(unit="px", page_size=list(page.size), crop=rect,
                     page_to_crop=[1, 0, 0, 1, -x, -y], crop_to_page=[1, 0, 0, 1, x, y])
    selector = dict(page=1, layer="png", transform=sha(transform),
                    polygon=polygon(corners(rect), page.size))
    return dict(address=dict(cell, selector=selector), transform=transform,
                pixels=sha(page.crop(rect).tobytes()))


def recognize(page, region, spec, folder):
    from adapters.ocr.layout.geometry import bounds, corners, polygon
    from adapters.ocr.engines.worker import STATS, tesseract

    rect = region["transform"]["crop"]
    x, y = rect[:2]
    crop = page.crop(rect)
    require(sha(crop.tobytes()) == region["pixels"], "pixels_changed")
    try:
        words = tesseract(crop, spec["dpi"], spec["language"],
                          profile=select(spec["profile"]["profile"]), bundle=folder)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("worker_timeout") from exc
    except (RuntimeError, OSError) as exc:
        raise ValueError("worker_failed") from exc
    for word in words:
        polygon(word["quad"], crop.size)
        require(math.isfinite(word["confidence"]) and word["text"].strip(), "invalid_word")
    result = dict(target=region, observation=words, value=None, address=None,
                  reason="no_words", confirmed=False, resources=STATS[-1].copy())
    if words:
        box = bounds([p for w in words for p in w["quad"]])
        points = [(x+u, y+v) for u, v in corners(box)]
        addr = region["address"]
        selector = dict(addr["selector"], polygon=polygon(points, page.size))
        result.update(address=dict(addr, selector=selector), reason="review_required",
                      value=" ".join(w["text"] for w in words))
    return result
