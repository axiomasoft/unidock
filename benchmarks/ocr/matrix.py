"""Declarative benchmark matrix runner (local_ocr x agent_profile from tools-config/2)."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
from typing import Any

from adapters.ocr.engines.tools_config import ToolsConfig
from adapters.providers import AgentFacade, MediaArtifact, SelectionPolicy
from benchmarks.corpus.core import ROOT

DEFAULT_TOOLS_CONFIG = ROOT / "deploy/tools.example.json"
DEFAULT_OUT = ROOT / "target/reports/ocr-matrix.json"


def build_matrix_plan(
    tools_config_path: Path = DEFAULT_TOOLS_CONFIG,
) -> list[dict[str, Any]]:
    """Expand tools-config/2 benchmark_matrix into concrete audited combination specs."""
    cfg = ToolsConfig.from_file(tools_config_path)
    bundle = cfg.agent_bundle
    if bundle is None:
        raise ValueError("tools_config_missing_agent_bundle")
    facade = AgentFacade(bundle)
    plan: list[dict[str, Any]] = []
    for combo in bundle.benchmark_matrix:
        prof = bundle.profiles.get(combo.agent_profile)
        if prof is None:
            plan.append({**combo.to_dict(), "status": "unknown_profile"})
            continue
        dummy = MediaArtifact(artifact_id="matrix-probe", address={"combo": combo.combo_id}, packing_mode="cell")
        decision = facade.select(combo.task_id, dummy, SelectionPolicy(preferred_profile=prof.profile_id))
        plan.append(
            {
                **combo.to_dict(),
                "driver": prof.driver,
                "model": prof.model,
                "model_family": prof.model_family,
                "effort": prof.effort,
                "privacy_tier": prof.privacy_tier,
                "cost_tier": prof.cost_tier,
                "enabled": prof.enabled,
                "eligible": decision.ok,
                "failure_status": decision.failure_status,
                "rejections": [list(r) for r in decision.rejections],
            }
        )
    return plan


def render_matrix_markdown(plan: Sequence[dict[str, Any]]) -> str:
    lines = [
        "# Матрица комбинаций OCR × агент-профиль",
        "",
        "| Комбинация | Локальный OCR | Профиль | Драйвер | Модель | Семейство | Effort | Статус |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in plan:
        status = "ready" if row.get("eligible") else str(row.get("failure_status") or row.get("status") or "disabled")
        lines.append(
            f"| `{row['id']}` | `{row['local_ocr']}` | `{row['agent_profile']}` | "
            f"`{row.get('driver', '-')}` | `{row.get('model', '-')}` | "
            f"`{row.get('model_family', '-')}` | `{row.get('effort') or '-'}` | `{status}` |"
        )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools-config", type=Path, default=DEFAULT_TOOLS_CONFIG)
    parser.add_argument("--dry-run", action="store_true", help="Validate matrix plan without calling agents")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    plan = build_matrix_plan(args.tools_config)
    payload = {
        "schema": "ocr-matrix/1",
        "tools_config": str(args.tools_config),
        "dry_run": bool(args.dry_run),
        "combinations": plan,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path = args.out.with_suffix(".md")
    md_path.write_text(render_matrix_markdown(plan), encoding="utf-8")
    print(f"Matrix: {len(plan)} combinations -> {args.out}")
    for row in plan:
        st = "ready" if row.get("eligible") else (row.get("failure_status") or row.get("status"))
        print(f"  {row['id']:28s} {row['local_ocr']:10s} + {row['agent_profile']:12s} ({row.get('model','-')}) [{st}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
