"""Markdown renderer for `benchmarks/ocr/matrix.py`."""

from __future__ import annotations

from typing import Any


def render_matrix_markdown(payload: dict[str, Any]) -> str:
    gate = payload.get("gold_gate") or {}
    mode_lbl = "non_promotable_silver_preview" if payload.get("non_promotable_silver_preview") else "gold_only"
    engines = payload.get("local_engines") or {}
    paddle = engines.get("paddle") or {}
    weights = paddle.get("weights") or {}
    critic_info = payload.get("critic_v2") or {}
    lines = [
        "# Матрица комбинаций OCR × агент-профиль",
        "",
        f"- Режим отбора эталонов: `{mode_lbl}`",
        f"- Подтверждённые человеком `gold_verified`: `{gate.get('gold_approved', 0)}/{gate.get('total_snapshots', 0)}` (formal eval ready: `{gate.get('eligible_for_formal_eval', False)}`)",
        "- Фиксированный фолбэк: `tesseract-best`",
        f"- Локальный ONNX: `available={paddle.get('available', False)}`, `recognizers={weights.get('available_recognizers', [])}`",
    ]
    if critic_info.get("weights_loaded"):
        lines.append(
            f"- `MultiTaskCellCriticV2`: загружен (`threshold={critic_info.get('threshold')}`, `sha256={str(critic_info.get('weights_sha256') or '')[:12]}`)"
        )
    lines.extend(
        [
            "",
            "| Комбинация | Локальный OCR | Профиль | Драйвер | Модель | Семейство | Effort | Статус |",
            "|---|---|---|---|---|---|---|---|",
        ]
    )
    for row in payload.get("combinations") or ():
        status = "ready" if row.get("eligible") else str(row.get("failure_status") or row.get("status") or "disabled")
        lines.append(
            f"| `{row['id']}` | `{row['local_ocr']}` | `{row['agent_profile']}` | "
            f"`{row.get('driver', '-')}` | `{row.get('model', '-')}` | "
            f"`{row.get('model_family', '-')}` | `{row.get('effort') or '-'}` | `{status}` |"
        )
    combos = payload.get("combinations") or ()
    sample_local = next((c.get("local_baseline") for c in combos if c.get("local_baseline")), None)
    if sample_local:
        lines.extend(
            [
                "",
                "## Локальная базовая линия и спорный хвост (`Blind-First`)",
                "",
                "| Документ | Итог | Matched | Miss | Extra | Crit | Topo | IoU | TEDS | CDM | Critic | Спорный хвост |",
                "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for code, m in sorted(sample_local.items()):
            tail = m.get("disputed_tail") or {}
            lines.append(
                f"| `{code}` | `{'PASS' if m.get('passed') else 'FAIL'}` | {m.get('matched', 0)} | "
                f"{m.get('missing_blocks', 0)} | {m.get('extra_blocks', 0)} | "
                f"{m.get('critical_mismatches', 0)} | {m.get('topology_diffs', 0)} | "
                f"{float(m.get('page_set_iou') or 0.0):.3f} | {float(m.get('teds_struct') or 0.0):.2f} | "
                f"{float(m.get('cdm') or 0.0):.3f} | {tail.get('critic_scored_cells', 0)} | "
                f"{tail.get('disputed_tail_count', 0)}/{tail.get('total_targets', 0)} |"
            )
    return "\n".join(lines) + "\n"
