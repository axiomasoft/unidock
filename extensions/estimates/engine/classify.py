"""Token/classifier-driven row, total, resource, tax, and passport classifiers (zero regexes)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

from extensions.estimates.training.classifiers import LinearMultiClassHead


def norm_text(text: str) -> str:
    return " ".join((text or "").split()).casefold().replace("ё", "е")


def extract_after_symbol(text: str, symbol: str) -> str | None:
    if symbol not in text:
        return None
    tail = text.split(symbol, 1)[1].strip()
    if not tail:
        return None
    token = tail.split()[0].strip(".,;:)(")
    return token or None


def extract_section_number(title: str) -> str | None:
    parts = (title or "").strip().split()
    if len(parts) < 2:
        return None
    cand = parts[1].strip(".,:;—-")
    if cand and any(ch.isdigit() for ch in cand):
        return cand
    return None


def is_title(weights: Mapping[str, Any], text: str) -> bool:
    low = norm_text(text)
    return any(norm_text(tok) in low for tok in weights["title_tokens"])


def detect_estimate_type(weights: Mapping[str, Any], text: str) -> str | None:
    low = norm_text(text)
    type_tokens: Mapping[str, Sequence[str]] = weights.get("estimate_type_tokens") or {}
    for est_type, tokens in type_tokens.items():
        if any(norm_text(tok) in low for tok in tokens):
            return est_type
    return None


def detect_calc_method(weights: Mapping[str, Any], text: str) -> str | None:
    low = norm_text(text)
    method_tokens: Mapping[str, Sequence[str]] = weights.get("calc_method_tokens") or {}
    for method, tokens in method_tokens.items():
        if any(norm_text(tok) in low for tok in tokens):
            return method
    return None


def classify_total_kind(
    weights: Mapping[str, Any],
    label: str,
    total_head: LinearMultiClassHead,
    has_rate: bool = False,
) -> str | None:
    low = norm_text(label)
    aliases: Mapping[str, Sequence[str]] = weights.get("total_label_aliases") or {}
    best_kind: str | None = None
    best_len = 0
    for kind, variants in aliases.items():
        for tok in variants:
            nt = norm_text(tok)
            if nt and nt in low and len(nt) > best_len:
                best_kind = kind
                best_len = len(nt)
    if best_kind is not None:
        return best_kind
    if total_head.is_trained():
        pred, conf = total_head.predict(label, {"has_rate": 1.0 if has_rate else 0.0})
        if pred is not None and conf >= float(weights.get("confidence_threshold", 0.6)):
            return pred
    return None


def classify_resource_type(weights: Mapping[str, Any], text: str) -> str:
    low = norm_text(text)
    res_tokens: Mapping[str, Sequence[str]] = weights.get("resource_type_tokens") or {}
    for rtype, tokens in res_tokens.items():
        if any(norm_text(tok) in low for tok in tokens):
            return rtype
    return "other"


def is_resource_row(
    weights: Mapping[str, Any],
    label: str,
    mapped_vals: Mapping[str, str],
    has_parent_item: bool,
) -> bool:
    if not has_parent_item or not label:
        return False
    low = norm_text(label)
    code_low = norm_text(mapped_vals.get("code", ""))
    row_tokens: Mapping[str, Sequence[str]] = weights.get("row_type_tokens") or {}
    res_markers = row_tokens.get("resource", ())
    return any(norm_text(tok) in low or (code_low and norm_text(tok) in code_low) for tok in res_markers)


def detect_section_level(weights: Mapping[str, Any], label: str) -> str | None:
    low = norm_text(label)
    row_tokens: Mapping[str, Sequence[str]] = weights.get("row_type_tokens") or {}
    for tok in row_tokens.get("chapter_header", ()):
        if low.startswith(norm_text(tok)):
            return "chapter"
    for tok in row_tokens.get("subsection_header", ()):
        if low.startswith(norm_text(tok)):
            return "subsection"
    for tok in row_tokens.get("section_header", ()):
        if low.startswith(norm_text(tok)):
            return "section"
    return None


def classify_row_type(
    weights: Mapping[str, Any],
    label: str,
    mapped_vals: Mapping[str, str],
    row_head: LinearMultiClassHead,
) -> str:
    low = norm_text(label)
    row_tokens: Mapping[str, Sequence[str]] = weights.get("row_type_tokens") or {}
    summary_tokens: Sequence[str] = weights.get("summary_row_tokens") or ("итого", "всего")
    total_dec = parse_decimal_exact(mapped_vals.get("total", ""))
    qty_dec = parse_decimal_exact(mapped_vals.get("qty", ""))
    price_dec = parse_decimal_exact(mapped_vals.get("price", ""))
    has_numbers = any(v is not None for v in (total_dec, qty_dec, price_dec))

    if low and any(norm_text(tok) in low for tok in row_tokens.get("subtotal", ())):
        return "subtotal"
    if low and any(low.startswith(norm_text(tok)) for tok in summary_tokens) and total_dec is not None:
        return "summary_row"
    if low and not has_numbers:
        sec_level = detect_section_level(weights, label)
        if sec_level == "subsection":
            return "subsection_header"
        if sec_level in ("chapter", "section"):
            return "section_header"
    if row_head.is_trained():
        feats = {
            "has_qty": 1.0 if qty_dec is not None else 0.0,
            "has_price": 1.0 if price_dec is not None else 0.0,
            "has_total": 1.0 if total_dec is not None else 0.0,
            "has_code": 1.0 if mapped_vals.get("code") else 0.0,
            "is_negative": 1.0 if (total_dec is not None and total_dec < 0) else 0.0,
            "text_only": 1.0 if (bool(low) and not has_numbers) else 0.0,
        }
        pred, conf = row_head.predict(label, feats)
        if pred is not None and conf >= float(weights.get("confidence_threshold", 0.6)):
            return pred
    return "item"


def is_returnable_label(weights: Mapping[str, Any], text: str) -> bool:
    low = norm_text(text)
    row_tokens: Mapping[str, Sequence[str]] = weights.get("row_type_tokens") or {}
    return any(norm_text(tok) in low for tok in row_tokens.get("returnable_row", ()))


def is_child_total_label(weights: Mapping[str, Any], text: str) -> bool:
    low = norm_text(text)
    prefixes: Sequence[str] = weights.get("child_total_prefixes") or ("в том числе", "в т.ч.")
    return any(low.startswith(norm_text(p)) for p in prefixes)


def is_deductible_label(weights: Mapping[str, Any], text: str, total_dec: Decimal | None) -> bool:
    low = norm_text(text)
    row_tokens: Mapping[str, Sequence[str]] = weights.get("row_type_tokens") or {}
    if any(norm_text(tok) in low for tok in row_tokens.get("deductible_row", ())):
        return True
    return total_dec is not None and total_dec < 0


def extract_tax_rate(weights: Mapping[str, Any], block_text: str, numbers: Sequence[Any]) -> str | None:
    low = norm_text(block_text)
    if not any(norm_text(tok) in low for tok in weights["tax_tokens"]):
        return None
    for obs in numbers:
        if obs.unit and "%" in obs.unit:
            return str(obs.value)
    for token in block_text.replace("%", " % ").replace("(", " ").replace(")", " ").split():
        val = parse_decimal_exact(token)
        if val is not None and Decimal("0") <= val <= Decimal("100"):
            return str(val)
    return None


def update_passport_from_text(
    weights: Mapping[str, Any],
    est: dict[str, Any],
    text: str,
) -> tuple[bool, bool]:
    """Extracts non-regex passport metadata cues from text blocks; returns (usn, vat_exempt)."""
    low = norm_text(text)
    ptok: Mapping[str, Sequence[str]] = weights.get("passport_field_tokens") or {}
    passport: dict[str, Any] = est["passport"]
    if est["estimate_number"] is None and "№" in text:
        num = extract_after_symbol(text, "№")
        if num:
            est["estimate_number"] = num
            passport["estimate_number"] = num
    if est["calc_method"] is None:
        cm = detect_calc_method(weights, text)
        if cm is not None:
            est["calc_method"] = cm
    for field in (
        "regulatory_base",
        "regulatory_amendments",
        "index_letter",
        "price_level",
        "generator",
        "reference",
        "contract_number",
        "object_address",
        "estimate_guid",
    ):
        if passport.get(field) is None and any(norm_text(t) in low for t in ptok.get(field, ())):
            val = " ".join(text.split())
            passport[field] = val
            if field in ("regulatory_base", "price_level") and est.get(field) is None:
                est[field] = val
    for labor_field in ("labor_hours_workers", "labor_hours_machinists"):
        if est.get(labor_field) is None and any(norm_text(t) in low for t in ptok.get(labor_field, ())):
            for tok in text.replace(":", " ").replace(";", " ").split():
                parsed = parse_decimal_exact(tok)
                if parsed is not None:
                    est[labor_field] = str(parsed)
                    break
    if any(norm_text(t) in low for t in ptok.get("scale_thousand", ())):
        passport["unit_scale_rub"] = 1000
    has_usn = any(norm_text(t) in low for t in ptok.get("usn_marker", ()))
    has_exempt = any(norm_text(t) in low for t in ptok.get("vat_exempt_marker", ()))
    return has_usn, has_exempt


def is_smeta_ru_structured_sheet(
    weights: Mapping[str, Any],
    sheet_name: str | None,
) -> bool:
    """Detect hidden Smeta.ru structured source/resource sheets (zero regexes)."""
    if not sheet_name:
        return False
    low = norm_text(sheet_name)
    cfg = weights.get("service_sheets") or {}
    structured = {norm_text(s) for s in cfg.get("smeta_ru_structured_sheets", ())}
    return low in structured


def classify_sheet_role(
    weights: Mapping[str, Any],
    sheet_name: str | None,
    visibility: str = "visible",
) -> str:
    """Classify spreadsheet tab into smeta_ru_structured, service_excluded, or content."""
    if is_smeta_ru_structured_sheet(weights, sheet_name):
        return "smeta_ru_structured"
    if is_service_sheet(weights, sheet_name, visibility):
        return "service_excluded"
    return "content"


def is_service_sheet(
    weights: Mapping[str, Any],
    sheet_name: str | None,
    visibility: str = "visible",
) -> bool:
    """Detect hidden/service spreadsheet tabs using model.json rules (zero regexes)."""
    if not sheet_name:
        return False
    if is_smeta_ru_structured_sheet(weights, sheet_name):
        return False
    low = norm_text(sheet_name)
    cfg = weights.get("service_sheets") or {}
    exact = {norm_text(s) for s in cfg.get("exclude_exact", ())}
    if low in exact:
        return True
    if visibility in ("hidden", "veryHidden", "very_hidden"):
        prefixes = tuple(norm_text(p) for p in cfg.get("exclude_prefixes", ()))
        suffixes = tuple(norm_text(s) for s in cfg.get("exclude_suffixes", ()))
        if any(p and low.startswith(p) for p in prefixes):
            return True
        if any(s and low.endswith(s) for s in suffixes):
            return True
    return False


def score_document_priority(weights: Mapping[str, Any], text: str) -> int:
    """Score document text/filename priority (+1 estimate tokens, -1 non-estimate tokens)."""
    low = norm_text(text)
    if not low:
        return 0
    cfg = weights.get("document_priority_tokens") or {}
    pos = sum(1 for tok in cfg.get("high_priority_estimate", ()) if norm_text(tok) in low)
    neg = sum(1 for tok in cfg.get("low_priority_non_estimate", ()) if norm_text(tok) in low)
    return pos - neg
