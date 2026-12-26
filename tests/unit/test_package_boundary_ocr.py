"""Companion OCR/core AST and contract gates for test_package_boundary.py (7 gates)."""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]

# Shrink-only allowlist of legacy functions exceeding 100 lines or 15 `if` branches.
COMPLEXITY_ALLOWLIST: frozenset[str] = frozenset(
    {
        "adapters/host/review/projector.py:db_rows_to_snapshot",
        "adapters/host/review/server.py:_make_handler",
        "adapters/ocr/assembly/stitching/horizontal_stitch.py:stitch_horizontal_pair",
        "adapters/ocr/cascade/critic.py:_compile_table_math_graph",
        "adapters/ocr/detection/milp/milp_solvers.py:_solve_dcel_fallback",
        "adapters/ocr/engines/tools_config_env.py:load_tools_config_from_env",
        "adapters/ocr/geometry/skew.py:glyph_nn_anisotropy_probs",
        "adapters/ocr/layout/page.py:read",
        "adapters/ocr/layout/ruled.py:recognize_table_grid",
        "adapters/ocr/layout/trust.py:text_layer_trustworthy",
        "adapters/ocr/layout/verify_grid.py:verify_tsr_grid",
        "adapters/ocr/pipeline/dedup.py:deduplicate_pages",
        "adapters/ocr/pipeline/headers.py:analyze_headers_and_epochs",
        "adapters/ocr/pipeline/pss.py:segment_page_stream",
        "adapters/ocr/service/local_table.py:table",
        "adapters/ocr/service/page_pipeline.py:observe_page",
        "adapters/ocr/verifier/hc4.py:eval_factor_consistent",
        "adapters/ocr/verifier/hc4.py:_tighten_factor",
        "adapters/ocr/verifier/hc4.py:run_hc4",
        "adapters/ocr/verifier/pipeline.py:verify_math_graph",
        "adapters/ocr/verifier/prefilter.py:run_prefilter",
        "adapters/ocr/verifier/solver_worker.py:_solve_single_variable",
        "adapters/ocr/verifier/solver_worker.py:solve_component",
        "adapters/providers/attempt.py:execute",
        "adapters/providers/drivers/base.py:execute",
        "adapters/providers/drivers/codex.py:_parse_output",
        "adapters/providers/transports/cli_base.py:run_bundle",
        "tools/chaos_gen/emitters_pdf.py:emit_pdf_bytes",
        "tools/chaos_gen/generator.py:build_doc_ir",
        "tools/eval/acceptance.py:cmd_evaluate_gates",
        "tools/eval/comparator.py:compare",
        "tools/eval/emit_passport.py:build_passport_payload",
        "tools/learning/__main__.py:main",
        "tools/learning/calibrate.py:fit_and_certify_calibrator",
        "tools/learning/dev_cohort.py:export_dev_bundle",
        "tools/learning/dev_cohort_intake.py:inspect_dev_cohort",
        "tools/learning/train.py:train_critic_v2_contour_a",
        "tools/security/audit.py:_match_atom",
        "benchmarks/corpus/core.py:scan",
        "benchmarks/corpus/snapshot_native.py:read_native_document",
        "benchmarks/corpus/snapshot_native_builders.py:build_sheet_blocks",
        "benchmarks/corpus/snapshot_native_builders.py:build_docx_blocks",
        "benchmarks/corpus/snapshot_visual_provider.py:synthesize_visual_with_provider",
        "benchmarks/ocr/ocr_summary.py:run_summary",
        "benchmarks/ocr/ocr_summary_agent.py:run_agent_escalation",
    }
)

_RU_UNIT_TOKENS = frozenset({"шт", "м2", "м3", "кг", "т", "п.м.", "ед."})


class OcrArchitectureGatesMixin:
    """Mixin adding the 7 T21 AST/contract gates onto PackageBoundary."""

    def test_method_lock_covers_ocr_runtime_closure(self) -> None:
        lock_path = ROOT / "engines/ocr/method.lock"
        locked: dict[str, str] = {}
        for line in lock_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            digest, rel = line.split()
            self.assertTrue((ROOT / rel).is_file(), f"method.lock references missing file: {rel}")  # type: ignore[attr-defined]
            locked[rel] = digest

        def resolve_mod(mod: str) -> Path | None:
            p = ROOT.joinpath(*mod.split("."))
            if p.with_suffix(".py").is_file():
                return p.with_suffix(".py")
            if (p / "__init__.py").is_file():
                return p / "__init__.py"
            return None

        seen: set[Path] = set()
        stack = [ROOT / "adapters/ocr/service/local.py"]
        while stack:
            cur = stack.pop()
            if cur in seen or not cur.is_file():
                continue
            seen.add(cur)
            if cur.relative_to(ROOT).parts[0] == "adapters":
                parent = cur.parent
                while parent != ROOT and (parent / "__init__.py").is_file():
                    if (parent / "__init__.py") not in seen:
                        stack.append(parent / "__init__.py")
                    parent = parent.parent
            tree = ast.parse(cur.read_bytes(), filename=str(cur))
            for node in ast.walk(tree):
                mods: list[str] = []
                if isinstance(node, ast.ImportFrom) and node.module and node.level == 0 and node.module.startswith(("adapters.", "ops.")):
                    mods.append(node.module)
                    mods.extend(f"{node.module}.{alias.name}" for alias in node.names)
                elif isinstance(node, ast.Import):
                    mods.extend(alias.name for alias in node.names if alias.name.startswith(("adapters.", "ops.")))
                for mod in mods:
                    rp = resolve_mod(mod)
                    if rp is not None and rp not in seen:
                        r_posix = rp.relative_to(ROOT).as_posix()
                        if r_posix.startswith(("adapters/ocr/", "adapters/common/", "adapters/providers/")) or r_posix in ("adapters/wire.py", "ops/scratch.py"):
                            stack.append(rp)

        missing = sorted({p.relative_to(ROOT).as_posix() for p in seen} - set(locked))
        self.assertEqual(missing, [], f"method.lock missing OCR runtime closure files: {missing}")  # type: ignore[attr-defined]

    def test_ocr_subpackage_dag_is_acyclic(self) -> None:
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

        self.assertEqual(sorted(graph.get("contracts", ())), [])  # type: ignore[attr-defined]
        self.assertLessEqual(graph.get("engines", set()), {"contracts"})  # type: ignore[attr-defined]
        # Layers 0..8 must never import back into legacy layout/.
        for lower in ("contracts", "engines", "geometry", "detection", "verification", "verifier", "arbitration", "pipeline", "assembly", "cascade"):
            self.assertNotIn("layout", graph.get(lower, set()), f"{lower} must not import layout")  # type: ignore[attr-defined]

        cycles: list[list[str]] = []

        def dfs(node: str, trail: list[str]) -> None:
            for nxt in sorted(graph.get(node, ())):
                if nxt in trail:
                    cycles.append(trail[trail.index(nxt) :] + [nxt])
                elif len(trail) < 16:
                    dfs(nxt, trail + [nxt])

        for start in sorted(graph):
            dfs(start, [start])
        self.assertEqual(cycles, [], f"cycles detected in adapters/ocr subpackage DAG: {cycles}")  # type: ignore[attr-defined]

    def test_no_private_cross_package_imports_or_calls(self) -> None:
        violations: list[str] = []
        for top in ("adapters", "tools", "ops", "benchmarks"):
            base = ROOT / top
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                src_pkg = path.relative_to(ROOT).parts[0]
                src_sub = path.relative_to(ROOT).parts[1] if len(path.relative_to(ROOT).parts) > 2 else ""
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                        m_parts = node.module.split(".")
                        if m_parts[0] not in ("adapters", "tools", "ops", "benchmarks"):
                            continue
                        is_cross_top = m_parts[0] != src_pkg
                        is_cross_bench = (src_pkg == "benchmarks" and m_parts[0] == "benchmarks" and len(m_parts) > 1 and m_parts[1] != src_sub)
                        if is_cross_top or is_cross_bench:
                            bad = [a.name for a in node.names if a.name.startswith("_") and not a.name.startswith("__")]
                            if bad:
                                violations.append(f"{rel}:{node.lineno} imports {bad} from {node.module}")
        self.assertEqual(violations, [], f"private cross-package imports: {violations}")  # type: ignore[attr-defined]

    def test_no_provider_transports_outside_providers(self) -> None:
        violations: list[str] = []
        providers_dir = (ROOT / "adapters/providers").resolve()
        for top in ("adapters", "tools", "ops", "benchmarks"):
            base = ROOT / top
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                if path.resolve().is_relative_to(providers_dir):
                    continue
                rel = path.relative_to(ROOT).as_posix()
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for node in ast.walk(tree):
                    mod = None
                    if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("adapters.providers.transports"):
                        mod = node.module
                    elif isinstance(node, ast.Import):
                        for a in node.names:
                            if a.name.startswith("adapters.providers.transports"):
                                mod = a.name
                    if mod is None:
                        continue
                    # Allow pure TransportPolicy import in tools_config.py; forbid cli_live / concrete drivers.
                    if mod == "adapters.providers.transports.transport":
                        continue
                    violations.append(f"{rel}:{node.lineno}:{mod}")
        self.assertEqual(violations, [], f"forbidden transport imports outside adapters/providers/: {violations}")  # type: ignore[attr-defined]

    def test_no_hardcoded_units_or_plan_paths_in_core(self) -> None:
        banned_paths = ("target/e05", "agy-cache")
        path_hits: list[str] = []
        unit_hits: list[str] = []
        for top in ("adapters", "tools", "ops", "benchmarks"):
            base = ROOT / top
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                txt = path.read_text(encoding="utf-8")
                for needle in banned_paths:
                    if needle in txt:
                        path_hits.append(f"{rel}:{needle}")
                if top == "benchmarks" or rel == "adapters/ocr/layout/trust.py":
                    continue
                tree = ast.parse(txt, filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
                        vals = {el.value for el in node.elts if isinstance(el, ast.Constant) and isinstance(el.value, str)}
                        if len(vals & _RU_UNIT_TOKENS) >= 3:
                            unit_hits.append(f"{rel}:{node.lineno}:{sorted(vals & _RU_UNIT_TOKENS)}")
        self.assertEqual(path_hits, [], f"legacy paths found: {path_hits}")  # type: ignore[attr-defined]
        self.assertEqual(unit_hits, [], f"hardcoded Russian unit sets found: {unit_hits}")  # type: ignore[attr-defined]

    def test_single_onnx_session_factory_and_no_global_model_caches(self) -> None:
        ort_hits: list[str] = []
        cache_hits: list[str] = []
        for top in ("adapters", "tools", "ops", "benchmarks"):
            base = ROOT / top
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                txt = path.read_text(encoding="utf-8")
                if rel != "adapters/common/onnx_factory.py" and "InferenceSession(" in txt:
                    ort_hits.append(rel)
                if rel.startswith("adapters/ocr/") and re.search(r"^_SESSIONS_CACHE\b|^_MODEL_CACHE\b", txt, re.M):
                    cache_hits.append(rel)
        self.assertEqual(ort_hits, [], f"InferenceSession() outside onnx_factory.py: {ort_hits}")  # type: ignore[attr-defined]
        self.assertEqual(cache_hits, [], f"global mutable model cache in adapters/ocr/: {cache_hits}")  # type: ignore[attr-defined]

    def test_function_complexity_ratchet(self) -> None:
        unexpected: list[str] = []
        for top in ("adapters", "tools", "benchmarks", "ops"):
            base = ROOT / top
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        flen = (node.end_lineno or node.lineno) - node.lineno + 1
                        ifs = sum(1 for x in ast.walk(node) if isinstance(x, ast.If))
                        key = f"{rel}:{node.name}"
                        if (flen > 100 or ifs > 15) and key not in COMPLEXITY_ALLOWLIST:
                            unexpected.append(f"{key} ({flen}L/{ifs}if)")
        self.assertEqual(unexpected, [], f"new/expanded complex functions exceed ratchet: {unexpected}")  # type: ignore[attr-defined]


__all__ = ["COMPLEXITY_ALLOWLIST", "OcrArchitectureGatesMixin"]
