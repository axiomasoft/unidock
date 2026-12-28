"""Reporting helpers for consolidated PDF/OCR benchmark summaries."""

import json
from decimal import Decimal

from adapters.host.projections.tables import decimal


def _wrap_table_items(code, page_no, method_sha, source_sha, obs_rows):
    items = []
    for idx, obs in enumerate(obs_rows, 1):
        items.append(
            {
                "address": {
                    "v": 1,
                    "space": "summary",
                    "rev": code,
                    "snap": f"snap-{code}",
                    "part": f"ocr{page_no}",
                    "ref": f"ocr{page_no}-row{idx}",
                    "selector": {"kind": "record", "path": [str(idx)]},
                },
                "value": {
                    "v": 1,
                    "row": idx,
                    "page": page_no,
                    "source_sha": source_sha,
                    "method": method_sha,
                    "cells": {},
                    "strings": {},
                    "observation": obs,
                },
            }
        )
    return items


def _is_numeric_expected(exp: str) -> bool:
    try:
        Decimal(exp)
        return True
    except Exception:
        return False


def _classify_error(predicted_text, expected_text, state, *, kind=None):
    """Classify a single target failure into comma, sign, zero, unit or frame."""
    if state in ("missing", "unknown", "value") or predicted_text is None:
        return "frame"
    pred = " ".join(predicted_text.split())
    exp = str(expected_text).strip()
    is_num = kind == "number" or (kind is None and _is_numeric_expected(exp))
    if is_num:
        dp = decimal(pred)
        try:
            de = Decimal(exp)
        except Exception:
            de = None
        if dp is not None and de is not None:
            if dp == -de and de != 0:
                return "sign"
            if (dp == 0) != (de == 0):
                return "zero"
            if dp != 0 and de != 0:
                ratio = abs(dp / de)
                if ratio in (
                    Decimal(10),
                    Decimal(100),
                    Decimal(1000),
                    Decimal("0.1"),
                    Decimal("0.01"),
                    Decimal("0.001"),
                ):
                    return "comma"
        pred_digits = "".join(c for c in pred if c.isdigit())
        exp_digits = "".join(c for c in exp if c.isdigit())
        if pred_digits and pred_digits == exp_digits:
            if ("-" in pred or "−" in pred) != exp.startswith("-"):
                return "sign"
            return "comma"
        if pred in ("", "0", "0,00", "0.00") or exp in ("0", "0.00"):
            return "zero"
    if kind in ("unit", "percent_label"):
        return "unit"
    return "frame"


def _render_markdown(summary_data):
    prog = summary_data["progress"]["runs"]["ocr_summary"]
    lines = [
        "# Сводный отчёт PDF/OCR",
        "",
        f"- **Метод OCR (`method.lock` SHA-256)**: `{summary_data['method_sha']}`",
        f"- **Baseline SHA-256 (`regression.json` inventory)**: `{summary_data['baseline_inventory_sha256']}`",
        f"- **Документов PDF в прогоне**: `{summary_data['pdf_count']}`",
        f"- **Целевых полей**: `{summary_data['total_targets']}`",
        "",
        "## Накопительная таблица режимов (`progress/1`)",
        "",
        "| Режим | Pair | Value | Wrong | Missing | Неверные адреса | Внешние вызовы |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for mode, data in prog["modes"].items():
        all_row = data["totals"]["all"]
        lines.append(
            f"| `{mode}` | {all_row['pair']} | {all_row['value']} | {all_row['wrong']} | "
            f"{all_row['missing']} | {all_row.get('address_wrong', 0)} | {all_row.get('external_calls', 0)} |"
        )
    lines.extend(["", "## Недоступные / не замеряемые в этой среде режимы", ""])
    for mode, reason in prog["unavailable"].items():
        lines.append(f"- `{mode}`: `{reason}`")

    lines.extend(["", "## Разбор ошибок по 5 классам (`comma`/`sign`/`zero`/`unit`/`frame`)", ""])
    lines.append("| Режим | comma | sign | zero | unit | frame |")
    lines.append("|---|---:|---:|---:|---:|---:|")
    for mode, errs in summary_data["error_classes"].items():
        lines.append(
            f"| `{mode}` | {errs.get('comma', 0)} | {errs.get('sign', 0)} | "
            f"{errs.get('zero', 0)} | {errs.get('unit', 0)} | {errs.get('frame', 0)} |"
        )

    lines.extend(["", "## Арифметические проверки", ""])
    for code, checks in summary_data["arithmetic"].items():
        lines.append(f"- `{code}`: `{json.dumps(checks, ensure_ascii=False, sort_keys=True)}`")

    lines.extend(["", "## Статусы страниц OCR", ""])
    lines.append(f"- `{json.dumps(summary_data['page_statuses'], ensure_ascii=False, sort_keys=True)}`")

    if summary_data.get("agy_escalation"):
        esc = summary_data["agy_escalation"]
        lines.extend(["", "## Живая эскалация спорного хвоста в `agy` (`EvidenceBundle` 300 DPI)", ""])
        lines.append(
            f"- **Попыток эскалации**: `{esc['attempted']}` (успешных ответов: `{esc['succeeded']}`, исправлено в `pair`: `{esc['recovered_pairs']}`)"
        )
        if esc.get("offloading"):
            lines.append(
                f"- **Gradual Offloading**: `{json.dumps(esc['offloading'], ensure_ascii=False, sort_keys=True)}`"
            )
        lines.append("")
        lines.append("| Документ | Стр. | Роль | Статус | Кандидат OCR | Ответ `agy` | Верно | Сек. |")
        lines.append("|---|---:|---|---|---|---|---|---:|")
        for item in esc["calls"]:
            lines.append(
                f"| `{item['code']}` | {item['page']} | `{item['role']}` | `{item['status']}` | "
                f"`{item['ocr_candidate']}` | `{item['agy_value']}` | `{item['correct']}` | {item['seconds']} |"
            )

    lines.extend(["", "## Ограничения приёмки", ""])
    lines.append(
        "- Штатное включение PDF/OCR по умолчанию остаётся закрытым до независимой 60-семейной "
        "выборки D15 и приёмки E05."
    )
    return "\n".join(lines) + "\n"


render_markdown = _render_markdown
