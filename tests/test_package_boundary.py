"""Consumer-specific comparison code must remain optional."""
import ast
import hashlib
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class PackageBoundary(unittest.TestCase):
    def test_d18_v1(self):
        # A breaking contract must coexist under a new name through the rollback window.
        for path, digest in {
            "adapters/host/host-ingest.json": "48ae3774197ec148903d4748d009e266ea2447c5412cefd8d8083b298a63766c",
            "adapters/host/host-response.json": "f1751633e2d7d350253c059c75cbfac52eff9016f3a00053b266de0915bc0499",
            "adapters/host/host-read.json": "b763fbd893fa45a9c9bca8136a5d22a079f2fc115a5ceeaa37c7b9e0250708f3",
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
                    self.assertNotIn("integrations/", path.read_text(), path)
        self.assertIn("integrations/", (ROOT/".dockerignore").read_text().splitlines())
        self.assertNotIn("integrations/", (ROOT/"ops/build.sh").read_text())
