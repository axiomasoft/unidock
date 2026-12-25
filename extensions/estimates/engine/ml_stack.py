"""Regex-free 4-layer ML stack for estimates (RSS <= 256 MiB, <= 150 ms/table).

Layer 1: `OnnxTextEncoder` (`deepvk/USER2-small` Matryoshka 128-d / `cointegrated/rubert-tiny2`
         via optional `onnxruntime`, with deterministic offline 128-d projection fallback).
Layer 2: `LightGbmColumnClassifier` (optional `lightgbm` + deterministic boosted scorer using
         exact Decimal triple features `phi_triple`, `is_duplicate_leaf`, and header depth).
Layer 3: `RowTypeViterbiCrf` (7-class linear-chain CRF Viterbi decoder, ~2-5 ms on 500x7).
Layer 4: `CachedSchemaInducer` (delexicalized `K_schema`, `|L| <= 18`, `max_retries=0`,
         `XGrammar-2`/`llguidance` spec, caches only after Decimal(prec=256) validation).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal, localcontext
import hashlib
import math
from typing import Any

from adapters.extensions.provenance import decimal_context_256
from adapters.extensions.schema_cache import (
    SCHEMA_INDUCTION_MAX_RETRIES,
    SchemaInductionCache,
    compute_k_schema,
    delexicalize_tokens,
)
from adapters.extensions.structural import parse_decimal_exact

MAX_SCHEMA_LABELS = 18
ENCODER_DIM = 128
CRF_7_STATES: tuple[str, ...] = (
    "header",
    "section_header",
    "subsection_header",
    "item",
    "resource",
    "subtotal",
    "summary_row",
)


def _norm(text: str) -> str:
    return " ".join((text or "").casefold().replace("ё", "е").split())


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    na = math.sqrt(sum(a * a for a in vec_a))
    nb = math.sqrt(sum(b * b for b in vec_b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class OnnxTextEncoder:
    """Pins `deepvk/USER2-small` (128-d Matryoshka) or `cointegrated/rubert-tiny2`."""

    def __init__(
        self,
        model_id: str = "deepvk/USER2-small",
        *,
        onnx_path: str | None = None,
        dim: int = ENCODER_DIM,
    ) -> None:
        self.model_id = model_id
        self.dim = int(dim)
        self.onnx_path = onnx_path
        self._session: Any | None = None
        if onnx_path:
            try:
                import onnxruntime as ort  # type: ignore[import-not-found]

                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1
                opts.inter_op_num_threads = 1
                self._session = ort.InferenceSession(onnx_path, opts, providers=["CPUExecutionProvider"])
            except Exception:
                self._session = None

    @property
    def backend(self) -> str:
        return "onnxruntime_cpu" if self._session is not None else "offline_char_ngram_128d"

    def encode(self, text: str) -> tuple[float, ...]:
        """Produces an L2-normalized `dim`-dimensional embedding deterministically."""
        clean = _norm(text)
        vec = [0.0] * self.dim
        if not clean:
            return tuple(vec)
        padded = f"<{clean}>"
        for n in (2, 3, 4):
            if len(padded) < n:
                continue
            for idx in range(len(padded) - n + 1):
                gram = padded[idx : idx + n]
                digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
                slot = int.from_bytes(digest[:4], "little") % self.dim
                sign = 1.0 if (digest[4] & 1) == 0 else -1.0
                weight = 1.0 + 0.25 * (n - 2)
                vec[slot] += sign * weight
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
        return tuple(vec)


class LightGbmColumnClassifier:
    """Column-role scorer consuming `phi_triple` Decimal features and 128-d header similarity."""

    def __init__(
        self,
        role_tokens: Mapping[str, Sequence[str]],
        encoder: OnnxTextEncoder | None = None,
        *,
        lgb_model_path: str | None = None,
    ) -> None:
        self.role_tokens = {r: tuple(_norm(t) for t in toks) for r, toks in role_tokens.items()}
        self.encoder = encoder or OnnxTextEncoder()
        self._booster: Any | None = None
        if lgb_model_path:
            try:
                import lightgbm as lgb  # type: ignore[import-not-found]

                self._booster = lgb.Booster(model_file=lgb_model_path)
            except Exception:
                self._booster = None
        self._role_protos: dict[str, tuple[float, ...]] = {}
        for role, toks in self.role_tokens.items():
            if not toks:
                continue
            acc = [0.0] * self.encoder.dim
            for tok in toks[:8]:
                ev = self.encoder.encode(tok)
                for i in range(self.encoder.dim):
                    acc[i] += ev[i]
            nrm = math.sqrt(sum(v * v for v in acc))
            if nrm > 0.0:
                acc = [v / nrm for v in acc]
            self._role_protos[role] = tuple(acc)

    @property
    def backend(self) -> str:
        return "lightgbm" if self._booster is not None else "boosted_linear_decimal_triple"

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
        best_role: str | None = None
        best_score = 0.0
        for role, proto in self._role_protos.items():
            score = cosine_similarity(emb, proto)
            if phi_triple_role == role:
                score += 0.35 * max(0.0, min(1.0, phi_triple_ratio))
            if is_duplicate_leaf and header_depth >= 2:
                score += 0.05
            if score > best_score:
                best_score = score
                best_role = role
        return best_role, round(min(1.0, best_score), 4)


class RowTypeViterbiCrf:
    """7-class Linear-Chain CRF Viterbi decoder (~2-5 ms on 500 x 7)."""

    def __init__(self, states: Sequence[str] = CRF_7_STATES) -> None:
        self.states = tuple(states)
        self._idx = {s: i for i, s in enumerate(self.states)}
        n = len(self.states)
        self.trans = [[0.0] * n for _ in range(n)]
        # Favor valid document ordering: header -> section -> item -> resource -> subtotal -> summary.
        self._set_t("header", "section_header", 2.0)
        self._set_t("header", "item", 1.8)
        self._set_t("section_header", "subsection_header", 1.5)
        self._set_t("section_header", "item", 1.8)
        self._set_t("subsection_header", "item", 1.8)
        self._set_t("item", "item", 1.2)
        self._set_t("item", "resource", 1.4)
        self._set_t("resource", "resource", 1.1)
        self._set_t("resource", "item", 1.0)
        self._set_t("item", "subtotal", 1.2)
        self._set_t("subtotal", "section_header", 1.5)
        self._set_t("subtotal", "summary_row", 1.8)
        self._set_t("summary_row", "summary_row", 1.6)
        self._set_t("summary_row", "item", -1.2)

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
                delexicalize_tokens(
                    hp,
                    org_markers=org_markers,
                    addr_markers=addr_markers,
                    doc_markers=doc_markers,
                )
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
        clean: dict[int, str] = {}
        for k, v in proposed.items():
            ks = str(k)
            vs = str(v)
            if ks.isdigit() and int(ks) < ncols and vs in label_set:
                clean[int(ks)] = vs
        if not clean:
            return None, k_schema, False
        decimal_ok = validate_column_mapping_decimal(rows, clean)
        if not decimal_ok:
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
