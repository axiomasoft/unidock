"""Rust <-> Python parity tests for crates/doc-geom and crates/verifier-core."""

from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from PIL import Image

from adapters.ocr.geometry.color import nick_binarize_lines_only, rgb_to_cielab
from adapters.ocr.geometry.skew import fold_to_pm45

ROOT = Path(__file__).resolve().parents[2]
DOC_GEOM_BIN = ROOT / "target/debug/doc-geom"


def _ensure_doc_geom_bin() -> Path:
    if DOC_GEOM_BIN.is_file():
        return DOC_GEOM_BIN
    cargo_bin = shutil.which("cargo")
    if cargo_bin is None:
        raise FileNotFoundError("cargo executable not found on PATH")
    try:
        proc = subprocess.run(  # noqa: S603
            [cargo_bin, "build", "--locked", "--offline", "-p", "unidock-doc-geom", "--bin", "doc-geom"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise unittest.SkipTest(
            "doc-geom binary unavailable in python-only environment without cargo offline cache"
        ) from exc
    if proc.returncode != 0:
        err = proc.stderr or ""
        if "no matching package" in err or "offline mode" in err:
            raise unittest.SkipTest(
                "doc-geom binary unavailable in python-only environment without cargo offline cache"
            )
        raise AssertionError(err)
    return DOC_GEOM_BIN


def _call_parity(payload: dict) -> dict:
    proc = subprocess.run(  # noqa: S603
        [str(_ensure_doc_geom_bin()), "parity"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(proc.stdout)


class RustPythonParityTests(unittest.TestCase):
    def test_rgb_to_cielab_parity(self) -> None:
        for r, g, b in ((0, 0, 0), (255, 255, 255), (200, 40, 40), (30, 80, 190), (128, 128, 128)):
            pl, pa, pb = rgb_to_cielab(r, g, b)
            out = _call_parity({"op": "rgb_to_cielab", "r": r, "g": g, "b": b})
            self.assertAlmostEqual(pl, out["l"], places=4)
            self.assertAlmostEqual(pa, out["a"], places=4)
            self.assertAlmostEqual(pb, out["b"], places=4)

    def test_fold_to_pm45_parity(self) -> None:
        for deg in (-120.0, -45.0, -12.3, 0.0, 17.5, 45.0, 46.0, 90.0, 137.2):
            self.assertAlmostEqual(
                fold_to_pm45(deg),
                _call_parity({"op": "fold_to_pm45", "deg": deg})["folded"],
                places=9,
            )

    def test_nick_binarize_parity_with_238_clamp(self) -> None:
        w, h = 24, 16
        # Include bright paper (>238) and dark horizontal stroke (<100) to verify the 238.0 clamp.
        pixels = [245 if (y != 8 or x < 4 or x > 19) else 40 for y in range(h) for x in range(w)]
        py_out = list(
            nick_binarize_lines_only(Image.frombytes("L", (w, h), bytes(pixels)), window=15, k=-0.15).tobytes()
        )
        rs_out = _call_parity(
            {"op": "nick_binarize", "width": w, "height": h, "window": 15, "k": -0.15, "pixels": pixels}
        )["pixels"]
        self.assertEqual(py_out, rs_out)

    def test_affine_roundtrip_parity(self) -> None:
        out = _call_parity({"op": "affine_roundtrip", "m": [1.5, 0.1, -0.1, 1.5, 12.0, -7.0], "x": 42.5, "y": 19.25})
        self.assertAlmostEqual(out["rx"], 42.5, places=9)
        self.assertAlmostEqual(out["ry"], 19.25, places=9)


if __name__ == "__main__":
    unittest.main()
