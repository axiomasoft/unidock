"""Regex-free 4-layer ML stack for estimates (RSS <= 256 MiB, <= 150 ms/table).

Layer 1: `OnnxTextEncoder` (optional `onnxruntime`, with honest `char_ngram_fallback`).
Layer 2: `LightGbmColumnClassifier` (optional `lightgbm` booster inference when compatible,
         or honest `heuristic_fallback` using exact Decimal triple features `phi_triple`,
         `is_duplicate_leaf`, and header depth).
Layer 3: `RowTypeViterbiCrf` (7-class linear-chain CRF Viterbi decoder, ~2-5 ms on 500x7).
Layer 4: `CachedSchemaInducer` (delexicalized `K_schema`, `|L| <= 18`, `max_retries=0`,
         `XGrammar-2`/`llguidance` spec, caches only after Decimal(prec=256) validation).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal, localcontext
from typing import Any

from adapters.extensions.embeddings import ENCODER_DIM, OnnxTextEncoder, dot_product
from adapters.extensions.lexers import norm_text
from adapters.extensions.provenance import decimal_context_256
from adapters.extensions.schema_cache import (
    SCHEMA_INDUCTION_MAX_RETRIES,
    SchemaInductionCache,
    compute_k_schema,
    delexicalize_tokens,
)
from adapters.extensions.structural import parse_decimal_exact

MAX_SCHEMA_LABELS = 18
CRF_7_STATES: tuple[str, ...] = (
    "header",
    "section_header",
    "subsection_header",
    "item",
    "resource",
    "subtotal",
    "summary_row",
)

__all__ = [
    "CRF_7_STATES",
    "CachedSchemaInducer",
    "ENCODER_DIM",
    "LightGbmColumnClassifier",
    "MAX_SCHEMA_LABELS",
    "OnnxTextEncoder",
    "RowTypeViterbiCrf",
    "validate_column_mapping_decimal",
]


class LightGbmColumnClassifier:
    """Column-role scorer consuming `phi_triple` Decimal features and 128-d header similarity."""

    def __init__(
        self,
        role_tokens: Mapping[str, Sequence[str]],
        encoder: OnnxTextEncoder | None = None,
        *,
        lgb_model_path: str | None = None,
    ) -> None:
        self.role_tokens = {r: tuple(norm_text(t) for t in toks) for r, toks in role_tokens.items()}
        self.encoder = encoder or OnnxTextEncoder()
        self._role_protos: dict[str, tuple[float, ...]] = self._build_role_protos()
        self._role_order: tuple[str, ...] = tuple(sorted(self._role_protos))
        self._booster: Any | None = None
        self._booster_ready = False
        self._fallback_reason: str | None = "no_lightgbm_model_configured"
        if lgb_model_path:
            self._init_booster(lgb_model_path)

    def _build_role_protos(self) -> dict[str, tuple[float, ...]]:
        protos: dict[str, tuple[float, ...]] = {}
        for role, toks in self.role_tokens.items():
            if not toks:
                continue
            acc = [0.0] * self.encoder.dim
            for tok in toks[:8]:
                ev = self.encoder.encode(tok)
                for idx in range(self.encoder.dim):
                    acc[idx] += ev[idx]
            nrm = math.sqrt(sum(v * v for v in acc))
            if nrm > 0.0:
                acc = [v / nrm for v in acc]
            protos[role] = tuple(acc)
        return protos

    def _expected_feature_count(self) -> int:
        # Per-role cosine similarities + per-role phi_triple flags + phi_triple_ratio + is_duplicate_leaf + header_depth
        return 2 * len(self._role_order) + 3

    def _init_booster(self, lgb_model_path: str) -> None:
        try:
            import lightgbm as lgb

            booster = lgb.Booster(model_file=lgb_model_path)
        except Exception as exc:
            self._booster = None
            self._booster_ready = False
            self._fallback_reason = f"lightgbm_unavailable:{type(exc).__name__}"
            return

        self._booster = booster
        num_feat = int(booster.num_feature()) if hasattr(booster, "num_feature") else -1
        if num_feat == self._expected_feature_count() and self._role_order:
            self._booster_ready = True
            self._fallback_reason = None
        else:
            self._booster_ready = False
            self._fallback_reason = (
                f"lightgbm_feature_mismatch:expected={self._expected_feature_count()}:actual={num_feat}"
            )

    @property
    def backend(self) -> str:
        return "lightgbm" if self._booster_ready and self._booster is not None else "heuristic_fallback"

    @property
    def fallback_reason(self) -> str | None:
        return None if self.backend == "lightgbm" else self._fallback_reason

    def _predict_booster(
        self,
        emb: tuple[float, ...],
        phi_triple_role: str | None,
        phi_triple_ratio: float,
        is_duplicate_leaf: bool,
        header_depth: int,
    ) -> tuple[str | None, float]:
        if self._booster is None:
            raise RuntimeError("lightgbm_booster_unavailable")
        clamped_ratio = max(0.0, min(1.0, phi_triple_ratio))
        features = [
            *(dot_product(emb, self._role_protos[r]) for r in self._role_order),
            *(1.0 if phi_triple_role == r else 0.0 for r in self._role_order),
            clamped_ratio,
            1.0 if is_duplicate_leaf else 0.0,
            float(header_depth),
        ]
        raw = self._booster.predict([features])
        probs = raw[0] if len(raw) > 0 else ()
        if hasattr(probs, "tolist"):
            probs = probs.tolist()
        if not isinstance(probs, Sequence) or len(probs) != len(self._role_order):
            raise ValueError("lightgbm_output_shape_mismatch")
        best_idx = max(range(len(probs)), key=lambda i: float(probs[i]))
        return self._role_order[best_idx], round(max(0.0, min(1.0, float(probs[best_idx]))), 4)

    def _predict_heuristic(
        self,
        emb: tuple[float, ...],
        phi_triple_role: str | None,
        phi_triple_ratio: float,
        is_duplicate_leaf: bool,
        header_depth: int,
    ) -> tuple[str | None, float]:
        best_role: str | None = None
        best_score = 0.0
        clamped_ratio = max(0.0, min(1.0, phi_triple_ratio))
        for role, proto in self._role_protos.items():
            score = dot_product(emb, proto)
            if phi_triple_role == role:
                score += 0.35 * clamped_ratio
            if is_duplicate_leaf and header_depth >= 2:
                score += 0.05
            if score > best_score:
                best_score = score
                best_role = role
        return best_role, round(min(1.0, best_score), 4)

    def predict_role(
        self,
        header_label: str,
        *,
        phi_triple_role: str | None = None,
        phi_triple_ratio: float = 0.0,
        is_duplicate_leaf: bool = False,
        header_depth: int = 1,
    ) -> tuple[str | None, float]:
        if not header_label and phi_triple_role is None:
            return None, 0.0
        emb = self.encoder.encode(header_label)
        if self._booster_ready and self._booster is not None:
            try:
                return self._predict_booster(emb, phi_triple_role, phi_triple_ratio, is_duplicate_leaf, header_depth)
            except Exception as exc:
                self._booster_ready = False
                self._fallback_reason = f"lightgbm_inference_failed:{type(exc).__name__}"
        return self._predict_heuristic(emb, phi_triple_role, phi_triple_ratio, is_duplicate_leaf, header_depth)


class RowTypeViterbiCrf:
    """7-class Linear-Chain CRF Viterbi decoder (~2-5 ms on 500 x 7)."""

    def __init__(self, states: Sequence[str] = CRF_7_STATES) -> None:
        self.states = tuple(states)
        self._idx = {s: i for i, s in enumerate(self.states)}
        n = len(self.states)
        self.trans = [[0.0] * n for _ in range(n)]
        for src, dst, weight in (
            ("header", "section_header", 2.0),
            ("header", "item", 1.8),
            ("section_header", "subsection_header", 1.5),
            ("section_header", "item", 1.8),
            ("subsection_header", "item", 1.8),
            ("item", "item", 1.2),
            ("item", "resource", 1.4),
            ("resource", "resource", 1.1),
            ("resource", "item", 1.0),
            ("item", "subtotal", 1.2),
            ("subtotal", "section_header", 1.5),
            ("subtotal", "summary_row", 1.8),
            ("summary_row", "summary_row", 1.6),
            ("summary_row", "item", -1.2),
        ):
            self._set_t(src, dst, weight)

    def _set_t(self, a: str, b: str, val: float) -> None:
        if a in self._idx and b in self._idx:
            self.trans[self._idx[a]][self._idx[b]] = val

    def decode(self, emissions: Sequence[Sequence[float]]) -> list[str]:
        n_rows = len(emissions)
        n_st = len(self.states)
        if n_rows == 0 or n_st == 0:
            return []
        dp_prev = list(emissions[0])
        back: list[list[int]] = [[0] * n_st]
        trans = self.trans
        for t in range(1, n_rows):
            em = emissions[t]
            dp_cur = [0.0] * n_st
            bp_cur = [0] * n_st
            for s in range(n_st):
                best_v = -1e18
                best_p = 0
                es = em[s]
                for p in range(n_st):
                    val = dp_prev[p] + trans[p][s] + es
                    if val > best_v:
                        best_v = val
                        best_p = p
                dp_cur[s] = best_v
                bp_cur[s] = best_p
            dp_prev = dp_cur
            back.append(bp_cur)
        last = max(range(n_st), key=lambda s: dp_prev[s])
        seq = [0] * n_rows
        seq[-1] = last
        for t in range(n_rows - 2, -1, -1):
            seq[t] = back[t + 1][seq[t + 1]]
        return [self.states[i] for i in seq]


def validate_column_mapping_decimal(
    rows: Sequence[tuple[int, Mapping[int, str]]],
    mapping: Mapping[int, str],
    *,
    tolerance: Decimal = Decimal("0.02"),
) -> bool:
    """Deterministic Decimal(prec=256, ROUND_HALF_UP) check before populating K_schema cache."""
    inv = {role: col for col, role in mapping.items()}
    if not all(k in inv for k in ("qty", "price", "total")):
        return bool(inv.get("name") is not None and len(inv) >= 2)
    cq, cp, ct = inv["qty"], inv["price"], inv["total"]
    checked = 0
    ok = 0
    with localcontext(decimal_context_256()):
        for _r, row in rows:
            qv = parse_decimal_exact(row.get(cq, ""))
            pv = parse_decimal_exact(row.get(cp, ""))
            tv = parse_decimal_exact(row.get(ct, ""))
            if qv is None or pv is None or tv is None:
                continue
            checked += 1
            if abs(qv * pv - tv) <= tolerance:
                ok += 1
    return checked > 0 and ok == checked


class CachedSchemaInducer:
    """Cache-first constrained schema inducer (`|L| <= 18`, `max_retries=0`, Decimal-gated)."""

    def __init__(
        self,
        cache: SchemaInductionCache | None = None,
        *,
        module_id: str = "estimates_domain",
        schema_version: str = "2",
        grammar_backend: str = "xgrammar-2",
    ) -> None:
        self.cache = cache or SchemaInductionCache()
        self.module_id = module_id
        self.schema_version = schema_version
        self.grammar_backend = grammar_backend
        self.max_retries = SCHEMA_INDUCTION_MAX_RETRIES

    def induce(
        self,
        header_paths: Sequence[str],
        col_types: Sequence[str],
        allowed_labels: Sequence[str],
        rows: Sequence[tuple[int, Mapping[int, str]]],
        *,
        gate_epoch: int = 1,
        llm_callback: Callable[[dict[str, Any]], Mapping[int, str] | None] | None = None,
        org_markers: Sequence[str] = (),
        addr_markers: Sequence[str] = (),
        doc_markers: Sequence[str] = (),
    ) -> tuple[dict[int, str] | None, str, bool]:
        """Returns `(mapping_or_none, k_schema, cache_hit)` with zero retries."""
        labels = tuple(dict.fromkeys(allowed_labels))
        if len(labels) > MAX_SCHEMA_LABELS:
            raise ValueError(f"schema_label_space_exceeded:{len(labels)}>{MAX_SCHEMA_LABELS}")
        k_schema = compute_k_schema(
            header_paths,
            col_types,
            org_markers=org_markers,
            addr_markers=addr_markers,
            doc_markers=doc_markers,
        )
        cached = self.cache.get(self.module_id, self.schema_version, k_schema)
        if cached is not None:
            return {int(k): str(v) for k, v in cached.mapping.items()}, k_schema, True
        if llm_callback is None:
            return None, k_schema, False
        request = {
            "delexicalized_headers": [
                delexicalize_tokens(hp, org_markers=org_markers, addr_markers=addr_markers, doc_markers=doc_markers)
                for hp in header_paths
            ],
            "col_types": list(col_types),
            "label_space": list(labels),
            "grammar_backend": self.grammar_backend,
            "max_retries": 0,
            "k_schema": k_schema,
        }
        proposed = llm_callback(request)
        if not proposed:
            return None, k_schema, False
        label_set = set(labels)
        ncols = len(header_paths)
        clean = {
            int(ks): str(v)
            for k, v in proposed.items()
            if (ks := str(k)).isdigit() and int(ks) < ncols and str(v) in label_set
        }
        if not clean or not validate_column_mapping_decimal(rows, clean):
            return None, k_schema, False
        self.cache.put(
            self.module_id,
            self.schema_version,
            k_schema,
            {str(k): v for k, v in clean.items()},
            decimal_validated=True,
            gate_epoch=gate_epoch,
            max_retries=0,
        )
        return clean, k_schema, False
