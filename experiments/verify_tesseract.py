"""Offline profile and isolation checks after experiments/build-pdf.sh --fetch."""

import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent / "pdf"))
from layers import GROUPS
from recovery import manifest
from tess_profile import ACTIVE, TESS, WORK, select
from worker import tesseract


class Profiles(unittest.TestCase):
    def test_trial_identity(self):
        reader = manifest({"dpi": 300})
        self.assertTrue(reader["trial"])
        self.assertFalse(reader["production"])
        self.assertEqual(reader["tesseract"], ACTIVE.manifest())
        self.assertEqual(reader["tesseract"]["lineage"], GROUPS["tesseract"])

    def test_isolation(self):
        a, b = select("best"), select("e05")
        self.assertEqual(a.manifest()["lineage"], b.manifest()["lineage"])
        for lang in ("rus", "eng"):
            self.assertNotEqual(a.model(lang).sha, b.model(lang).sha)
            for profile in (a, b):
                mounts = profile.mounts(lang)
                self.assertEqual(mounts[::3], ["--ro-bind", "--ro-bind"])
                self.assertEqual(mounts[1], profile.model(lang).path)
                self.assertEqual(mounts[2], f"/lang/{lang}.traineddata")
                self.assertEqual(mounts[5], "/lang/configs/tsv")
        with self.assertRaises(ValueError):
            select("latest")
        with self.assertRaises(ValueError):
            a.mounts("rus+eng")

    def test_no_fallback(self):
        with tempfile.TemporaryDirectory(dir=WORK) as tmp:
            path = Path(tmp) / "rus.traineddata"
            model = ACTIVE.model("rus")
            trial = replace(ACTIVE, models=(replace(model, path=path),))
            with self.assertRaises(ValueError):
                trial.mounts("rus")
            path.write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                trial.mounts("rus")
            path.unlink()
            path.symlink_to(model.path)
            with self.assertRaises(ValueError):
                trial.mounts("rus")

    def test_real_weights(self):
        ACTIVE.check()
        for lang, line in [("rus", "Кирпич 0,8"), ("eng", "TOTAL 123")]:
            with self.subTest(profile=ACTIVE.name, lang=lang):
                details = subprocess.check_output(
                    [TESS / "bin/combine_tessdata", "-l", ACTIVE.model(lang).path],
                    env={"LD_LIBRARY_PATH": str(TESS / "lib/x86_64-linux-gnu")},
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                mode = 0 if ACTIVE.name == "best" else 1
                self.assertIn(f"int_mode={mode},", details)
                image = Image.new("RGB", (500, 100), "white")
                font = ImageFont.truetype("DejaVuSans.ttf", 48)
                ImageDraw.Draw(image).text((20, 10), line, font=font, fill="black")
                words = tesseract(image, 300, lang)
                self.assertEqual(" ".join(w["text"] for w in words), line)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        for name in ("best", "e05"):
            env = dict(os.environ)
            env.pop("FS_TESSERACT_PROFILE", None)
            if name == "e05":
                env["FS_TESSERACT_PROFILE"] = name
            subprocess.run([sys.executable, "-B", __file__, name], env=env, check=True)
    else:
        if sys.argv.pop() != ACTIVE.name:
            raise RuntimeError("unexpected Tesseract profile")
        print(ACTIVE.name, ACTIVE.revision, flush=True)
        unittest.main()
