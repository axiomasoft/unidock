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
            "schemas/host/v1/host-ingest.json": "85dd7ae4da0d6ada2d93e3334b99566c255218a8b3e6b104a7042926eb11a0d1",
            "schemas/host/v1/host-response.json": "b03a570332d5aa0623ed07354f909d2fc8e702ccd247e42082a26dafe580c297",
            "schemas/host/v1/host-read.json": "d60df9a9c4e4dcc281d040f61894cc5a7068ae1aa8367189ef351062b74a8dea",
            "schemas/v1/address.json": "7f36131573bc5b2e27920835f9d3b07cfe4b38a8134b2bf886b3dd68749e285b",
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
                    self.assertNotIn("unidock-unidock", content, path)
        self.assertFalse((ROOT / "integrations").exists(), "host-specific integrations/ must not exist in package")
        self.assertFalse((ROOT / "plan").exists(), "legacy plan/ must not exist; use backlog/")
        self.assertFalse((ROOT / "experiments").exists(), "legacy experiments/ must not exist")
        self.assertFalse((ROOT / "examples").exists(), "legacy examples/ must not exist")
        self.assertNotIn("integrations/", (ROOT/"ops/build.sh").read_text())
        for directory in ("crates", "bins", "adapters", "ops", "tools", "benchmarks", "migrations/pg19", "migrations/seeds"):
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

    def test_core_packages_have_no_domain_lexicon(self):
        lexemes = (
            "ндс",
            "руб",
            "наименование",
            "расцен",
            "чел.-ч",
            "маш.-ч",
            "estimate_header",
            "estimate_rows",
            "_estimate_",
            "agelto",
        )
        # Strictly frozen legacy debt only; never add new files here.
        legacy_allowlist = {
            # Matches pinned key names inside benchmarks/baseline/regression.json.
            "benchmarks/corpus/score.py",
        }
        for top in ("adapters", "ops", "tools", "benchmarks"):
            for path in (ROOT / top).rglob("*.py"):
                rel = path.relative_to(ROOT).as_posix()
                if rel in legacy_allowlist:
                    continue
                text = path.read_text(encoding="utf-8").casefold()
                for lex in lexemes:
                    self.assertNotIn(lex, text, f"domain lexeme {lex!r} in core {rel}")
        for top in ("crates", "bins"):
            for path in (ROOT / top).rglob("*.rs"):
                if "tests" in path.parts or path.name == "proptest_suite.rs":
                    continue
                rel = path.relative_to(ROOT).as_posix()
                raw = path.read_text(encoding="utf-8")
                prod = raw.split("#[cfg(test)]", 1)[0].casefold()
                for lex in lexemes:
                    self.assertNotIn(lex, prod, f"domain lexeme {lex!r} in Rust core {rel}")
        # Ensure previously leaked domain parsers and unit literals stay out of core.
        for path in (ROOT / "crates/readers/src").rglob("*.rs"):
            prod = path.read_text(encoding="utf-8").split("#[cfg(test)]", 1)[0]
            self.assertNotIn("detect_gge_profile", prod, path)
            self.assertNotIn("gge_minstroy", prod, path)
        gsfx_prod = (ROOT / "crates/readers/src/office/gsfx.rs").read_text(encoding="utf-8").split("#[cfg(test)]", 1)[0]
        for tok in ("PriceBase", "PriceCurr", "Tzr", "Tzm", "ItogRes", "Koefficients", "2B0470FD-477C-4359-9F34-EEBE36B7D340"):
            self.assertNotIn(tok, gsfx_prod, f"domain token {tok!r} in core gsfx.rs")
        for ocr_rel in ("adapters/ocr/layout/ruled.py", "adapters/ocr/pipeline/document.py"):
            ocr_text = (ROOT / ocr_rel).read_text(encoding="utf-8")
            for unit_tok in ("шт", "кг", "км"):
                self.assertNotIn(unit_tok, ocr_text, f"hardcoded unit {unit_tok!r} in {ocr_rel}")

    def test_adapter_module_size(self):
        for path in (ROOT / "adapters").rglob("*.py"):
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, 500, f"{path.relative_to(ROOT)} has {lines} lines (>500)")

    def test_python_module_size_bounds(self):
        for top in ("adapters", "extensions", "tools", "ops", "benchmarks"):
            base = ROOT / top
            if not base.exists():
                continue
            for path in base.rglob("*.py"):
                lines = len(path.read_text(encoding="utf-8").splitlines())
                self.assertLessEqual(lines, 500, f"{path.relative_to(ROOT)} has {lines} lines (>500)")

    def test_no_hardcoded_doc_ids_or_coordinate_tables_in_code(self):
        doc_id_re = re.compile(
            r"\b(?:EST|NEG|MIX|SPEC|RATE|ARC)-(?:PDF|XLSX|XLS|DOCX|DOC|GSFX|ZIP|RTF)-[A-Z0-9-]+\b"
        )
        coord_table_re = re.compile(r"^\s*(?:CONTROLS|CANVAS_SIZES|COLUMNS)\s*=\s*\{", re.M)
        for top in ("adapters", "tools", "ops", "benchmarks", "extensions"):
            base = ROOT / top
            if not base.exists():
                continue
            for path in base.rglob("*.py"):
                rel = path.relative_to(ROOT).as_posix()
                text = path.read_text(encoding="utf-8")
                self.assertIsNone(
                    doc_id_re.search(text),
                    f"hardcoded corpus document ID in {rel}",
                )
                self.assertIsNone(
                    coord_table_re.search(text),
                    f"hardcoded coordinate/column table in {rel}",
                )
        tables_py = (ROOT / "adapters/host/projections/tables.py").read_text(encoding="utf-8")
        self.assertNotIn("if k == 8:", tables_py, "SSR layout magic offset must not live in core Table")

    def test_extensions_no_regex(self):
        for base_name in ("extensions", "adapters/extensions"):
            base = ROOT / base_name
            if not base.exists():
                continue
            for path in base.rglob("*.py"):
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertNotIn(
                                alias.name.split(".")[0],
                                ("re", "regex"),
                                f"regex import forbidden in {path.relative_to(ROOT)}",
                            )
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        self.assertNotIn(
                            node.module.split(".")[0],
                            ("re", "regex"),
                            f"regex import forbidden in {path.relative_to(ROOT)}",
                        )
