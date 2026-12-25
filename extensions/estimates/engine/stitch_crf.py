"""18-state Linear-Chain CRF + hard FSM transition mask for estimate row stitching.

Zero regex imports: all lexicons come from external `model.json` (`stitcher_tokens`).
Uses `python-crfsuite` when installed and a trained model file is provided, else
deterministic pure-Python Viterbi decoding with exact 18x18 FSM masks.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from adapters.extensions.structural import parse_decimal_exact

STITCH_STATES: tuple[str, ...] = (
    "B_ITEM",
    "I_ITEM_WRAP",
    "I_RES_OZP",
    "I_RES_EM",
    "I_RES_ZPM",
    "I_RES_MAT",
    "I_RES_COEF",
    "I_RES_EQUIP",
    "I_RES_DEDUCT",
    "I_RES_NR_SP",
    "B_SECTION",
    "B_SUBSECTION",
    "SUB_SECTION",
    "SUB_PAGE_CF",
    "SUB_PAGE_BF",
    "DUP_CARRY_ROW",
    "GRAND_TOTAL",
    "ORPHAN_GAP",
)

RESOURCE_STATES: frozenset[str] = frozenset(
    {
        "I_RES_OZP",
        "I_RES_EM",
        "I_RES_ZPM",
        "I_RES_MAT",
        "I_RES_COEF",
        "I_RES_EQUIP",
        "I_RES_DEDUCT",
        "I_RES_NR_SP",
    }
)

RESOURCE_STATE_TO_TYPE: dict[str, str] = {
    "I_RES_OZP": "labor",
    "I_RES_EM": "machine",
    "I_RES_ZPM": "labor",
    "I_RES_MAT": "material",
    "I_RES_COEF": "other",
    "I_RES_EQUIP": "equipment",
    "I_RES_DEDUCT": "other",
    "I_RES_NR_SP": "overhead",
}

_NUMERIC_ROLES = ("quantity", "unit_price_curr", "total_price_curr", "total_price_base", "unit_price_base")
_CONTINUATION_STATES: frozenset[str] = frozenset({"I_ITEM_WRAP", *RESOURCE_STATES})


def has_value(row: Mapping[str, Any], field: str) -> bool:
    val = row.get(field)
    return val is not None and str(val).strip() != ""


def has_numeric_payload(row: Mapping[str, Any]) -> bool:
    for field in _NUMERIC_ROLES:
        val = row.get(field)
        if val is not None and parse_decimal_exact(str(val)) is not None:
            return True
    return False


def _norm(text: str) -> str:
    return " ".join(text.casefold().replace("\u00a0", " ").split())


def _match_any(low: str, phrases: Sequence[str]) -> bool:
    if not low:
        return False
    for phrase in phrases:
        p = _norm(str(phrase))
        if not p:
            continue
        if len(p) <= 3:
            toks = [t.strip(".,:;()[]") for t in low.split()]
            if p in toks:
                return True
        elif p in low:
            return True
    return False


def default_stitcher_tokens() -> dict[str, tuple[str, ...]]:
    return {
        "sub_page_cf": (),
        "sub_page_bf": (),
        "res_ozp": (),
        "res_em": (),
        "res_zpm": (),
        "res_mat": (),
        "res_coef": (),
        "res_equip": (),
        "res_deduct": (),
        "res_nr_sp": (),
    }


def load_stitcher_tokens(weights: Mapping[str, Any] | None) -> dict[str, tuple[str, ...]]:
    base = default_stitcher_tokens()
    if not weights:
        return base
    raw = weights.get("stitcher_tokens") or {}
    for key in list(base):
        vals = raw.get(key)
        if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes)):
            base[key] = tuple(str(v) for v in vals)
    return base


def extract_row_features(
    row: Mapping[str, Any],
    prev_row: Mapping[str, Any] | None,
    *,
    tokens: Mapping[str, Sequence[str]],
    crossed_gap: bool = False,
    is_duplicate: bool = False,
) -> dict[str, Any]:
    """Extract regex-free structural and lexical features for CRF tagging."""
    rtype = str(row.get("row_type") or "item")
    low = _norm(str(row.get("name") or ""))
    p_page = prev_row.get("page") if prev_row is not None else None
    c_page = row.get("page")
    page_step = (c_page - p_page) if isinstance(p_page, int) and isinstance(c_page, int) else 0
    return {
        "row_type": rtype,
        "has_pos": has_value(row, "source_position_number"),
        "has_code": has_value(row, "code"),
        "has_name": has_value(row, "name"),
        "has_unit": has_value(row, "unit"),
        "has_num": has_numeric_payload(row),
        "is_dup": is_duplicate,
        "crossed_gap": crossed_gap,
        "page_step": page_step,
        "is_cf": _match_any(low, tokens.get("sub_page_cf", ())),
        "is_bf": _match_any(low, tokens.get("sub_page_bf", ())),
        "res_ozp": _match_any(low, tokens.get("res_ozp", ())),
        "res_em": _match_any(low, tokens.get("res_em", ())),
        "res_zpm": _match_any(low, tokens.get("res_zpm", ())),
        "res_mat": _match_any(low, tokens.get("res_mat", ())),
        "res_coef": _match_any(low, tokens.get("res_coef", ())),
        "res_equip": _match_any(low, tokens.get("res_equip", ())),
        "res_deduct": _match_any(low, tokens.get("res_deduct", ())),
        "res_nr_sp": _match_any(low, tokens.get("res_nr_sp", ())),
    }


def _unary_scores(feat: Mapping[str, Any], *, has_active_item: bool) -> dict[str, float]:
    scores = {st: -2.0 for st in STITCH_STATES}
    if feat["is_dup"]:
        scores["DUP_CARRY_ROW"] = 10.0
        return scores
    if feat["is_cf"]:
        scores["SUB_PAGE_CF"] = 9.0
        return scores
    if feat["is_bf"]:
        scores["SUB_PAGE_BF"] = 9.0
        return scores

    rtype = feat["row_type"]
    if rtype == "section_header":
        scores["B_SECTION"] = 8.0
        return scores
    if rtype == "subsection_header":
        scores["B_SUBSECTION"] = 8.0
        return scores
    if rtype == "subtotal":
        scores["SUB_SECTION"] = 8.0
        return scores
    if rtype == "summary_row":
        scores["GRAND_TOTAL"] = 8.0
        return scores

    # Resource rows explicitly tagged or matching external stitcher_tokens.
    res_map = (
        ("res_zpm", "I_RES_ZPM"),
        ("res_ozp", "I_RES_OZP"),
        ("res_em", "I_RES_EM"),
        ("res_equip", "I_RES_EQUIP"),
        ("res_deduct", "I_RES_DEDUCT"),
        ("res_nr_sp", "I_RES_NR_SP"),
        ("res_coef", "I_RES_COEF"),
        ("res_mat", "I_RES_MAT"),
    )
    if rtype == "resource" or (has_active_item and not feat["has_pos"] and any(feat[k] for k, _ in res_map)):
        if feat["crossed_gap"]:
            scores["ORPHAN_GAP"] = 8.5
            return scores
        for fkey, state in res_map:
            if feat[fkey]:
                scores[state] = 7.5
                return scores
        if rtype == "resource":
            scores["I_RES_MAT"] = 6.5
            return scores

    # Orphan numeric row without identity (name/pos/code).
    no_id = not feat["has_pos"] and not feat["has_code"]
    if feat["has_num"] and (not feat["has_name"] or (no_id and not feat["has_unit"])):
        if feat["crossed_gap"] or not has_active_item:
            scores["ORPHAN_GAP"] = 8.0
        else:
            scores["I_ITEM_WRAP"] = 6.0
            scores["ORPHAN_GAP"] = 2.0
        return scores

    scores["B_ITEM"] = 6.0
    if not feat["has_num"] and not feat["has_name"] and not feat["has_code"]:
        scores["ORPHAN_GAP"] = 5.0
    return scores


class RowSequenceCrf:
    """18-state Linear-Chain CRF with hard FSM masks forbidding merges across gaps."""

    def __init__(self, *, weights: Mapping[str, Any] | None = None, model_path: Path | str | None = None) -> None:
        self.tokens = load_stitcher_tokens(weights)
        self.model_path = Path(model_path) if model_path is not None else None
        self._tagger: Any | None = None
        if self.model_path is not None and self.model_path.is_file():
            try:
                import pycrfsuite  # type: ignore[import-not-found]

                tagger = pycrfsuite.Tagger()
                tagger.open(str(self.model_path))
                self._tagger = tagger
            except Exception:
                self._tagger = None

    @property
    def backend(self) -> str:
        return "pycrfsuite" if self._tagger is not None else "pure_python_viterbi_fsm"

    def _to_crfsuite_features(self, feats: Sequence[Mapping[str, Any]]) -> list[list[str]]:
        out: list[list[str]] = []
        for f in feats:
            items = [f"{k}={v}" for k, v in sorted(f.items())]
            out.append(items)
        return out

    def decode(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        dup_indices: frozenset[int] = frozenset(),
        missing_gap_pairs: frozenset[tuple[int, int]] = frozenset(),
    ) -> list[str]:
        """Decode exact 18-state labels with hard FSM gap-barrier enforcement."""
        if not rows:
            return []
        feats: list[dict[str, Any]] = []
        prev: Mapping[str, Any] | None = None
        for idx, row in enumerate(rows):
            crossed = False
            if prev is not None and isinstance(prev.get("page"), int) and isinstance(row.get("page"), int):
                p_l, p_r = int(prev["page"]), int(row["page"])
                if (p_l, p_r) in missing_gap_pairs:
                    crossed = True
                elif p_r > p_l:
                    for a, b in missing_gap_pairs:
                        if p_l <= a and b <= p_r:
                            crossed = True
                            break
            feats.append(
                extract_row_features(
                    row,
                    prev,
                    tokens=self.tokens,
                    crossed_gap=crossed,
                    is_duplicate=(idx in dup_indices),
                )
            )
            prev = row

        if self._tagger is not None:
            raw_labels = list(self._tagger.tag(self._to_crfsuite_features(feats)))
        else:
            raw_labels = self._viterbi_decode(feats)

        # Hard FSM post-mask: guarantee zero illegal continuations across gaps or without active B_ITEM.
        masked: list[str] = []
        active_item = False
        for feat, label in zip(feats, raw_labels):
            if label in ("B_SECTION", "B_SUBSECTION", "SUB_SECTION", "GRAND_TOTAL"):
                active_item = False
                masked.append(label)
                continue
            if feat["crossed_gap"] and label in _CONTINUATION_STATES:
                active_item = False
                masked.append("ORPHAN_GAP")
                continue
            if label in _CONTINUATION_STATES and not active_item:
                masked.append("ORPHAN_GAP")
                continue
            if label == "B_ITEM":
                active_item = True
            masked.append(label)
        return masked

    def _viterbi_decode(self, feats: Sequence[Mapping[str, Any]]) -> list[str]:
        n = len(feats)
        dp: list[dict[str, float]] = []
        back: list[dict[str, str]] = []
        active_item = False

        u0 = _unary_scores(feats[0], has_active_item=False)
        dp.append({st: (u0[st] - 50.0 if st in _CONTINUATION_STATES else u0[st]) for st in STITCH_STATES})
        back.append({st: "" for st in STITCH_STATES})
        if max(dp[0], key=dp[0].get) == "B_ITEM":
            active_item = True

        for t in range(1, n):
            ut = _unary_scores(feats[t], has_active_item=active_item)
            cur_dp: dict[str, float] = {}
            cur_back: dict[str, str] = {}
            for st in STITCH_STATES:
                best_score = -1e9
                best_prev = "B_ITEM"
                for pst in STITCH_STATES:
                    trans = 0.0
                    if st == "I_ITEM_WRAP" and pst == "B_ITEM":
                        trans = 1.5
                    elif st in RESOURCE_STATES and pst in ("B_ITEM", *RESOURCE_STATES):
                        trans = 1.2
                    elif st in _CONTINUATION_STATES and pst in ("B_SECTION", "B_SUBSECTION", "SUB_SECTION", "GRAND_TOTAL"):
                        trans = -50.0
                    if feats[t]["crossed_gap"] and st in _CONTINUATION_STATES:
                        trans = -100.0
                    sc = dp[t - 1][pst] + trans + ut[st]
                    if sc > best_score:
                        best_score = sc
                        best_prev = pst
                cur_dp[st] = best_score
                cur_back[st] = best_prev
            dp.append(cur_dp)
            back.append(cur_back)
            top = max(cur_dp, key=cur_dp.get)
            if top == "B_ITEM":
                active_item = True
            elif top in ("B_SECTION", "B_SUBSECTION", "SUB_SECTION", "GRAND_TOTAL"):
                active_item = False

        labels = [""] * n
        labels[-1] = max(dp[-1], key=dp[-1].get)
        for t in range(n - 2, -1, -1):
            labels[t] = back[t + 1][labels[t + 1]]
        return labels
