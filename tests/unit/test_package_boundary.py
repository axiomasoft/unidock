"""Consumer-specific comparison code must remain optional."""
import ast
import hashlib
import os
import re
from unittest.mock import patch
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]


class PackageBoundary(unittest.TestCase):
    def test_explicit_corpus_checkout(self):
        from benchmarks.corpus import checkout
        from ops.scratch import Scratch

        with patch.dict(os.environ), Scratch() as name:
            folder = Path(name)
            os.environ.pop("FS_CORPUS_SOURCE", None)
            self.assertIsNone(checkout())
            alias = folder / "alias"
            alias.symlink_to(folder)
            for unsafe in ("", "relative", str(alias), str(folder / "absent")):
                os.environ["FS_CORPUS_SOURCE"] = unsafe
                with self.assertRaises(ValueError):
                    checkout()
            os.environ["FS_CORPUS_SOURCE"] = str(folder)
            self.assertEqual(checkout(), folder)

    def test_d18_v1(self):
        # A breaking contract must coexist under a new name through the rollback window.
        for path, digest in {
            "schemas/host/v1/host-ingest.json": "48ae3774197ec148903d4748d009e266ea2447c5412cefd8d8083b298a63766c",
            "schemas/host/v1/host-response.json": "f1751633e2d7d350253c059c75cbfac52eff9016f3a00053b266de0915bc0499",
            "schemas/host/v1/host-read.json": "b763fbd893fa45a9c9bca8136a5d22a079f2fc115a5ceeaa37c7b9e0250708f3",
            "schemas/v1/address.json": "b4e951f0ef44013dbbd49450886296f86e4387dc6a1e89c8de4f1d29c2031546",
        }.items():
            self.assertEqual(hashlib.sha256((ROOT/path).read_bytes()).hexdigest(), digest, path)

    def test_no_consumer_dependency(self):
        for name in ("adapters", "ops", "benchmarks"):
            for path in (ROOT/name).rglob("*.py"):
                for node in ast.walk(ast.parse(path.read_bytes())):
                    if isinstance(node, ast.ImportFrom):
                        self.assertNotEqual((node.module or "").split(".")[0], "integrations", path)
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertNotEqual(alias.name.split(".")[0], "integrations", path)
        for directory in ("crates", "bins"):
            for path in (ROOT/directory).rglob("*"):
                if path.suffix in (".rs", ".toml"):
                    content = path.read_text()
                    self.assertNotIn("integrations/", content, path)
                    self.assertNotIn("extensions/", content, path)
                    self.assertNotIn("plan/", content, path)
                    self.assertNotIn("experiments/", content, path)
                    self.assertNotIn("FS_LAB", content, path)
                    self.assertNotIn("fasynthes-fasynthes", content, path)
        self.assertFalse((ROOT / "integrations").exists(), "host-specific integrations/ must not exist in package")
        self.assertFalse((ROOT / "plan").exists(), "legacy plan/ must not exist; use backlog/")
        self.assertFalse((ROOT / "experiments").exists(), "legacy experiments/ must not exist")
        self.assertFalse((ROOT / "examples").exists(), "legacy examples/ must not exist")
        self.assertNotIn("integrations/", (ROOT/"ops/build.sh").read_text())
        for directory in ("crates", "bins", "adapters", "ops", "migrations/pg19", "migrations/seeds"):
            base = ROOT / directory
            if not base.exists():
                continue
            for path in base.rglob("*"):
                if path.is_file() and path.suffix in (".rs", ".toml", ".py", ".sql", ".json"):
                    content = path.read_text(encoding="utf-8")
                    self.assertNotIn("estimates_domain", content, f"domain leak in core file {path}")
                    self.assertNotIn("tz_domain", content, f"domain leak in core file {path}")

    def test_no_sys_path_insert_or_inverted_imports(self):
        forbidden = {
            "adapters": {"experiments", "benchmarks", "tests", "examples", "extensions"},
            "ops": {"benchmarks", "tests", "experiments", "examples", "extensions"},
            "benchmarks": {"tests", "examples", "experiments", "extensions"},
            "tests": {"experiments"},
            "extensions": {"benchmarks", "experiments", "tests", "examples"},
        }
        for name in ("adapters", "ops", "benchmarks", "tests", "tools", "extensions"):
            for path in (ROOT / name).rglob("*.py"):
                text = path.read_text()
                tree = ast.parse(text, filename=str(path))
                for node in ast.walk(tree):
                    if (
                        isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "insert"
                        and isinstance(node.func.value, ast.Attribute)
                        and node.func.value.attr == "path"
                        and isinstance(node.func.value.value, ast.Name)
                        and node.func.value.value.id == "sys"
                    ):
                        self.fail(f"sys.path.insert found in {path}")
                    if name not in forbidden:
                        continue
                    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        top = node.module.split(".")[0]
                        self.assertNotIn(top, forbidden[name], f"{path}: from {node.module}")
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            top = alias.name.split(".")[0]
                            self.assertNotIn(top, forbidden[name], f"{path}: import {alias.name}")

    def test_method_lock_clean_and_valid(self):
        lock = ROOT / "engines/ocr/method.lock"
        lines = [ln for ln in lock.read_text().splitlines() if ln.strip()]
        self.assertTrue(lines)
        for line in lines:
            expected, rel = line.split()
            self.assertFalse(rel.startswith("experiments/"), rel)
            self.assertNotIn("darkline", rel, rel)
            target = ROOT / rel
            self.assertTrue(target.is_file(), rel)
            actual = hashlib.sha256(target.read_bytes()).hexdigest()
            self.assertEqual(actual, expected, rel)

    def test_pure_python_packages_no_mixed_assets(self):
        for name in ("adapters", "tools"):
            base = ROOT / name
            for path in base.rglob("*"):
                if path.is_file():
                    self.assertNotIn(
                        path.suffix,
                        (".json", ".sql", ".lock"),
                        f"non-code asset inside Python package: {path.relative_to(ROOT)}",
                    )

    def test_no_legacy_numbered_reports_paths(self):
        legacy = re.compile(r"""["']reports/\d+""")
        for name in ("adapters", "ops", "benchmarks", "tests", "tools", "extensions"):
            for path in (ROOT / name).rglob("*.py"):
                self.assertIsNone(legacy.search(path.read_text()), f"legacy reports/ path in {path}")
