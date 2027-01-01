"""Regression cases for published repository facts and the consumer registry."""

import gzip
import re
import tomllib
import unittest
from pathlib import Path

from ops.scratch import Scratch
from tests.component_status import REGISTRY, check_component_status, packages, registry_errors, tables

ROOT = Path(__file__).resolve().parents[2]


class ComponentStatusTests(unittest.TestCase):
    def test_quick_start_uses_the_pinned_toolchain(self) -> None:
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        pinned = tomllib.loads((ROOT / "rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]["channel"]
        for version in re.findall(r"Rust (\d+\.\d+\.\d+)", readme):
            self.assertEqual(version, pinned)
        self.assertIn("(rust-toolchain.toml)", readme)

    def test_registry_rejects_inventory_status_and_consumer_drift(self) -> None:
        registry = (ROOT / REGISTRY).read_text(encoding="utf-8")
        self.assertEqual(registry_errors(ROOT, registry), [])
        gate = next(line for line in registry.splitlines() if line.startswith("| `fs.lib_gate`"))
        cargo = next(
            line for line in registry.splitlines() if line.startswith("| `unidock-") and " | действует |" in line
        )
        cases = [
            (registry.replace(gate, ""), "missing", "inventory mismatch"),
            (registry + "\n" + gate, "duplicate", "duplicate component"),
            (registry.replace(gate, gate.replace("действует", "?")), "status", "expected component"),
            (registry.replace(gate, gate.split("](")[0] + "](../../rust-toolchain.toml) |"), "link", "no reference"),
            (
                registry.replace(cargo, cargo.replace("действует", "заготовка")),
                "Cargo",
                "dependencies and status",
            ),
        ]
        for changed, case, message in cases:
            with self.subTest(case=case):
                self.assertIn(message, " ".join(registry_errors(ROOT, changed)))

    def test_only_logical_tables(self) -> None:
        with Scratch() as folder_name:
            root = Path(folder_name)
            folder = root / "migrations/pg19"
            folder.mkdir(parents=True)
            (folder / "test.sql").write_text(
                "CREATE TABLE IF NOT EXISTS fs.lib_example (id int) PARTITION BY LIST (id);\n"
                "CREATE TABLE fs.lib_child PARTITION OF fs.lib_example DEFAULT;\n"
                "CREATE TEMP TABLE tmp (id int);\n"
                "create table another(id int);\n",
                encoding="utf-8",
            )
            self.assertEqual(tables(root), {"fs.lib_example", "fs.another"})

    def test_links_from_inactive_libraries_are_not_live_dependencies(self) -> None:
        with Scratch() as folder_name:
            root = Path(folder_name)
            for name, dependency in [
                ("bins/tool", 'alias = { package="live", path="../../crates/live" }'),
                ("crates/live", 'other = "*"'),
                ("crates/other", ""),
                ("crates/unused", 'helper = "*"'),
                ("crates/helper", ""),
            ]:
                folder = root / name
                folder.mkdir(parents=True)
                (folder / "Cargo.toml").write_text(
                    f'[package]\nname="{folder.name}"\n[dependencies]\n{dependency}', encoding="utf-8"
                )
            self.assertEqual(
                packages(root),
                dict(tool="действует", live="действует", other="действует", unused="заготовка", helper="заготовка"),
            )

    def test_stale_facts_fail_repository_check(self) -> None:
        with Scratch() as folder_name:
            root = Path(folder_name)
            (root / REGISTRY).parent.mkdir(parents=True)
            (root / REGISTRY).write_text("", encoding="utf-8")
            (root / "AGENTS.md").write_text("`001..015`", encoding="utf-8")
            (root / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.101.0"', encoding="utf-8")
            folder = root / "corpus/snapshots"
            folder.mkdir(parents=True)
            with gzip.open(folder / "example.snapshot.json.gz", "wt", encoding="utf-8") as stream:
                stream.write('{"status":"silver","cohort":"validation"}')
            (root / "README.md").write_text(
                "Rust 1.99.1, 45 схем, `status=gold_verified`, `cohort=validation`", encoding="utf-8"
            )
            with self.assertRaises(SystemExit) as error:
                check_component_status(root)
            for msg in ("rust-toolchain.toml", "schemas/SHA256SUMS", "migrations/pg19/SHA256SUMS", "status/cohort"):
                self.assertIn(msg, str(error.exception))
