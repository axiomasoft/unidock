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
            "schemas/v1/cell.json": "d5b43db96cd186d4fea429d7a4617df3385b6e4b684e5142d5a5e677554bbe48",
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
                    self.assertNotIn("procurement_reconcile", content, f"domain leak in core file {path}")
        for sql_path in (ROOT / "crates/pg/sql").glob("*.sql"):
            sql_text = sql_path.read_text(encoding="utf-8").casefold()
            for banned_tok in ("'darkline'", "'poppler'", "'gge'"):
                self.assertNotIn(banned_tok, sql_text, f"banned/domain token {banned_tok} in {sql_path}")

    def test_no_sys_path_insert_or_inverted_imports(self):
        forbidden = {
            "adapters": {"experiments", "benchmarks", "tests", "examples", "extensions", "tools"},
            "ops": {"benchmarks", "tests", "experiments", "examples", "extensions", "tools"},
            "benchmarks": {"tests", "examples", "experiments", "extensions"},
            "tools": {"extensions", "tests", "benchmarks", "experiments", "examples"},
            "tests": {"experiments"},
            "extensions": {"benchmarks", "experiments", "tests", "examples", "tools"},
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

    def test_extensions_no_cross_extension_imports(self):
        ext_root = ROOT / "extensions"
        ext_names = {p.name for p in ext_root.iterdir() if p.is_dir() and not p.name.startswith("__")}
        for ext_name in sorted(ext_names):
            for path in (ext_root / ext_name).rglob("*.py"):
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        parts = node.module.split(".")
                        if len(parts) >= 2 and parts[0] == "extensions" and parts[1] in ext_names and parts[1] != ext_name:
                            self.fail(f"cross-extension import in {path.relative_to(ROOT)}: from {node.module}")
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            parts = alias.name.split(".")
                            if len(parts) >= 2 and parts[0] == "extensions" and parts[1] in ext_names and parts[1] != ext_name:
                                self.fail(f"cross-extension import in {path.relative_to(ROOT)}: import {alias.name}")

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
        banned = {"re", "regex", "sre_compile", "sre_parse", "fnmatch", "lark", "spacy"}
        for base_name in ("extensions", "adapters/extensions"):
            base = ROOT / base_name
            if not base.exists():
                continue
            for path in base.rglob("*.py"):
                rel = path.relative_to(ROOT)
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertNotIn(
                                alias.name.split(".")[0],
                                banned,
                                f"forbidden regex/parser import {alias.name!r} in {rel}",
                            )
                    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        self.assertNotIn(
                            node.module.split(".")[0],
                            banned,
                            f"forbidden regex/parser import {node.module!r} in {rel}",
                        )
                    elif isinstance(node, ast.Call) and node.args:
                        is_dyn_import = (
                            (isinstance(node.func, ast.Name) and node.func.id == "__import__")
                            or (
                                isinstance(node.func, ast.Attribute)
                                and node.func.attr == "import_module"
                            )
                        )
                        if is_dyn_import and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                            top = node.args[0].value.split(".")[0]
                            self.assertNotIn(
                                top,
                                banned,
                                f"dynamic forbidden import {node.args[0].value!r} in {rel}",
                            )

    def test_extensions_runtime_audithook_blocks_hidden_regex(self):
        import subprocess
        import sys

        probe = r'''
import importlib, pathlib, sys
root = pathlib.Path(".").resolve()
ext_roots = (str(root / "extensions") + "/", str(root / "adapters" / "extensions") + "/")
banned = {"re", "regex", "sre_compile", "sre_parse", "fnmatch", "lark", "spacy"}
violations = []

def _hook(event, args):
    if event != "import" or not args:
        return
    mod = str(args[0]).split(".")[0]
    if mod not in banned:
        return
    frame = sys._getframe(1)
    # Skip Python import machinery frames so we inspect the actual importer frame.
    while frame is not None and (
        frame.f_code.co_filename.startswith("<frozen importlib")
        or frame.f_code.co_filename.endswith("/importlib/__init__.py")
    ):
        frame = frame.f_back
    if frame is not None and frame.f_code.co_filename.startswith(ext_roots):
        violations.append((mod, frame.f_code.co_filename))
        raise PermissionError(f"blocked_hidden_regex:{mod}:{frame.f_code.co_filename}")

sys.addaudithook(_hook)

# Adversarial check: direct imports of hidden regex backends from extensions/ MUST be blocked.
for target_mod in ("fnmatch", "sre_compile", "re"):
    sys.modules.pop(target_mod, None)
    fake_code = compile(
        f"import {target_mod}",
        str(root / "extensions" / "_probe.py"),
        "exec",
    )
    try:
        exec(fake_code, {})
        raise AssertionError(f"audithook failed to block {target_mod} inside extensions/")
    except PermissionError as exc:
        assert f"blocked_hidden_regex:{target_mod}" in str(exc), exc
violations.clear()

# Run real extensions end-to-end under the active audithook.
from decimal import Decimal
from adapters.extensions import DomainBlock, DomainDocument, NumericObservation
from extensions.estimates import EstimateExtension
from extensions.tz import TechnicalSpecExtension

est_doc = DomainDocument(
    doc_id="ah_est",
    family_id="fam_ah",
    cohort="validation",
    blocks=(DomainBlock("t1", page=1, role="table", text="", table={
        "rows": 2, "cols": 3,
        "cells": [
            {"row": 0, "col": 0, "text": "Наименование"},
            {"row": 0, "col": 1, "text": "Кол-во"},
            {"row": 0, "col": 2, "text": "Стоимость"},
            {"row": 1, "col": 0, "text": "Монтаж"},
            {"row": 1, "col": 1, "text": "2"},
            {"row": 1, "col": 2, "text": "100,00"},
        ],
    }),),
)
EstimateExtension().analyze(est_doc)
tz_doc = DomainDocument(
    doc_id="ah_tz",
    family_id="fam_ah",
    cohort="validation",
    blocks=(DomainBlock("p1", page=1, role="paragraph", text="Шкаф IP54 ГОСТ 12345",
                        numbers=(NumericObservation("10", Decimal("10"), "кВт"),)),),
)
TechnicalSpecExtension().analyze(tz_doc)
if (root / "extensions" / "procurement_reconcile" / "__init__.py").is_file():
    from extensions.procurement_reconcile import ProcurementReconcileExtension
    ProcurementReconcileExtension().analyze(tz_doc)
assert not violations, violations
print("AUDITHOOK_OK")
'''
        res = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("AUDITHOOK_OK", res.stdout)

    def test_no_inline_json_schema_dicts_in_python(self) -> None:
        violations: list[str] = []
        for pkg in ("adapters", "ops", "tools", "benchmarks"):
            base = ROOT / pkg
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for node in ast.walk(tree):
                    if not isinstance(node, ast.Dict):
                        continue
                    str_keys = {
                        k.value
                        for k in node.keys
                        if isinstance(k, ast.Constant) and isinstance(k.value, str)
                    }
                    if "$schema" in str_keys or (
                        "additionalProperties" in str_keys and "properties" in str_keys
                    ):
                        violations.append(f"{rel}:{node.lineno}")
        self.assertEqual(
            violations,
            [],
            f"inline JSON Schema dict(s) found outside schemas/: {violations}",
        )

    def test_providers_no_ocr_cascade_import(self) -> None:
        providers_dir = ROOT / "adapters/providers"
        violations: list[str] = []
        for path in sorted(providers_dir.rglob("*.py")):
            tree = ast.parse(path.read_bytes(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    if node.module.startswith("adapters.ocr.cascade") or node.module == "adapters.ocr.engines.tools_config":
                        violations.append(f"{path.relative_to(ROOT)}:{node.lineno}:{node.module}")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("adapters.ocr.cascade") or alias.name == "adapters.ocr.engines.tools_config":
                            violations.append(f"{path.relative_to(ROOT)}:{node.lineno}:{alias.name}")
        self.assertEqual(violations, [], f"circular import in adapters/providers/: {violations}")

    def test_all_drivers_max_retries_zero(self) -> None:
        from adapters.providers.drivers import default_driver_registry

        reg = default_driver_registry()
        self.assertTrue(reg.list_ids())
        for drv in reg.all():
            self.assertEqual(drv.max_retries, 0, drv.driver_id)

    def test_no_provider_internals_in_callers(self) -> None:
        banned_names = {
            "DirectCliConfig",
            "AgyDirectAdapter",
            "CodexDirectAdapter",
            "build_cli_adapter",
        }
        violations: list[str] = []
        for pkg in ("benchmarks", "tools"):
            base = ROOT / pkg
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module:
                        if node.module.startswith(("adapters.providers.drivers", "adapters.providers.transports")):
                            violations.append(f"{rel}:{node.lineno}:{node.module}")
                        for alias in node.names:
                            if alias.name in banned_names:
                                violations.append(f"{rel}:{node.lineno}:{alias.name}")
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name.startswith(("adapters.providers.drivers", "adapters.providers.transports")):
                                violations.append(f"{rel}:{node.lineno}:{alias.name}")
                    elif isinstance(node, ast.Call):
                        if (
                            isinstance(node.func, ast.Attribute)
                            and node.func.attr == "which"
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id == "shutil"
                            and node.args
                            and isinstance(node.args[0], ast.Constant)
                            and node.args[0].value in ("agy", "codex")
                        ):
                            violations.append(f"{rel}:{node.lineno}:shutil.which({node.args[0].value})")
        self.assertEqual(violations, [], f"provider internals leaked into callers: {violations}")

    def test_no_prompt_override_in_callers(self) -> None:
        violations: list[str] = []
        for pkg in ("benchmarks", "tools"):
            base = ROOT / pkg
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call):
                        for kw in node.keywords:
                            if kw.arg == "prompt_override":
                                violations.append(f"{rel}:{node.lineno}")
        self.assertEqual(violations, [], f"inline prompt_override found in callers: {violations}")

    def test_no_direct_provider_cli_subprocess_outside_providers(self) -> None:
        violations: list[str] = []
        providers_dir = (ROOT / "adapters/providers").resolve()
        for pkg in ("adapters", "ops", "tools", "benchmarks"):
            base = ROOT / pkg
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                if path.resolve().is_relative_to(providers_dir):
                    continue
                tree = ast.parse(path.read_bytes(), filename=str(path))
                uses_subprocess = False
                cli_literals: list[int] = []
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        if any(alias.name == "subprocess" for alias in node.names):
                            uses_subprocess = True
                    elif isinstance(node, ast.ImportFrom) and node.module == "subprocess":
                        uses_subprocess = True
                    elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "subprocess":
                        uses_subprocess = True
                    elif isinstance(node, (ast.List, ast.Tuple)) and node.elts:
                        first = node.elts[0]
                        if isinstance(first, ast.Constant) and first.value in ("agy", "codex"):
                            cli_literals.append(node.lineno)
                if uses_subprocess and cli_literals:
                    rel = path.relative_to(ROOT).as_posix()
                    violations.append(f"{rel}:{cli_literals}")
        self.assertEqual(
            violations,
            [],
            f"direct CLI provider subprocess call(s) outside adapters/providers/: {violations}",
        )

    def test_method_lock_covers_ocr_runtime_closure(self) -> None:
        lock_path = ROOT / "engines/ocr/method.lock"
        locked: dict[str, str] = {}
        for line in lock_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            digest, rel = line.split()
            target = ROOT / rel
            self.assertTrue(target.is_file(), f"method.lock references missing file: {rel}")
            locked[rel] = digest

        def resolve_mod(mod: str) -> Path | None:
            p = ROOT.joinpath(*mod.split("."))
            if p.with_suffix(".py").is_file():
                return p.with_suffix(".py")
            if (p / "__init__.py").is_file():
                return p / "__init__.py"
            return None

        entry = ROOT / "adapters/ocr/service/local.py"
        seen: set[Path] = set()
        stack = [entry]
        while stack:
            cur = stack.pop()
            if cur in seen or not cur.is_file():
                continue
            seen.add(cur)
            rel_parts = cur.relative_to(ROOT).parts
            if rel_parts[0] == "adapters":
                parent = cur.parent
                while parent != ROOT and (parent / "__init__.py").is_file():
                    init_p = parent / "__init__.py"
                    if init_p not in seen:
                        stack.append(init_p)
                    parent = parent.parent
            tree = ast.parse(cur.read_bytes(), filename=str(cur))
            for node in ast.walk(tree):
                mods: list[str] = []
                if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    if node.module.startswith(("adapters.", "ops.")):
                        mods.append(node.module)
                        for alias in node.names:
                            mods.append(f"{node.module}.{alias.name}")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith(("adapters.", "ops.")):
                            mods.append(alias.name)
                for mod in mods:
                    rp = resolve_mod(mod)
                    if rp is not None and rp not in seen:
                        r_posix = rp.relative_to(ROOT).as_posix()
                        if r_posix.startswith(("adapters/ocr/", "adapters/common/", "adapters/providers/")) or r_posix in ("adapters/wire.py", "ops/scratch.py"):
                            stack.append(rp)

        closure = {p.relative_to(ROOT).as_posix() for p in seen}
        missing = sorted(closure - set(locked))
        self.assertEqual(missing, [], f"method.lock missing OCR runtime closure files: {missing}")

    def test_ocr_subpackage_dag_is_acyclic(self) -> None:
        from collections import defaultdict

        ocr_root = ROOT / "adapters/ocr"
        graph: dict[str, set[str]] = defaultdict(set)
        for path in sorted(ocr_root.rglob("*.py")):
            parts = path.relative_to(ocr_root).parts
            if len(parts) < 2:
                continue
            src = parts[0]
            tree = ast.parse(path.read_bytes(), filename=str(path))
            for node in ast.walk(tree):
                mod = None
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("adapters.ocr."):
                    mod = node.module.split(".")[2]
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith("adapters.ocr."):
                            mod = alias.name.split(".")[2]
                if mod and mod != src:
                    graph[src].add(mod)

        # Layer-0 contracts must have zero outgoing imports to other OCR subpackages.
        self.assertEqual(sorted(graph.get("contracts", ())), [])
        # Engines must only depend on contracts (never cascade/layout/geometry/service).
        self.assertLessEqual(graph.get("engines", set()), {"contracts"})

        cycles: list[list[str]] = []

        def dfs(node: str, trail: list[str]) -> None:
            for nxt in sorted(graph.get(node, ())):
                if nxt in trail:
                    cycles.append(trail[trail.index(nxt) :] + [nxt])
                elif len(trail) < 16:
                    dfs(nxt, trail + [nxt])

        for start in sorted(graph):
            dfs(start, [start])
        self.assertEqual(cycles, [], f"cycles detected in adapters/ocr subpackage DAG: {cycles}")
