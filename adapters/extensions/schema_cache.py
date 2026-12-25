"""Content-addressed `K_schema` cache and regex-free Unicode-category delexicalizer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
from typing import Any
import unicodedata

SCHEMA_INDUCTION_MAX_RETRIES = 0


def _is_numeric_token(tok: str) -> bool:
    has_digit = False
    for ch in tok:
        cat = unicodedata.category(ch)
        if cat == "Nd":
            has_digit = True
        elif ch in (",", ".", "-", "+", "/", "%"):
            continue
        else:
            return False
    return has_digit


def _looks_like_doc_id(tok: str) -> bool:
    has_alpha = any(unicodedata.category(c).startswith("L") for c in tok)
    has_digit = any(unicodedata.category(c) == "Nd" for c in tok)
    return has_alpha and has_digit and any(sep in tok for sep in ("-", "/", "_"))


def delexicalize_tokens(
    text: str,
    *,
    org_markers: Sequence[str] = (),
    addr_markers: Sequence[str] = (),
    doc_markers: Sequence[str] = (),
) -> str:
    """Replaces org/address/doc-id/numeric spans using Unicode categories (zero regexes)."""
    org_set = {m.casefold() for m in org_markers}
    addr_set = {m.casefold() for m in addr_markers}
    doc_set = {m.casefold() for m in doc_markers}
    out: list[str] = []
    for raw in (text or "").split():
        stripped = raw.strip(",.;:()[]{}\"'")
        low = stripped.casefold()
        if not low:
            continue
        if low in org_set:
            out.append("<ORG>")
        elif low in addr_set:
            out.append("<ADDR>")
        elif low in doc_set or _looks_like_doc_id(stripped):
            out.append("<DOC_ID>")
        elif _is_numeric_token(stripped):
            out.append("<NUM>")
        else:
            out.append(low)
    return " ".join(out)


def compute_k_schema(
    header_paths: Sequence[str],
    col_types: Sequence[str],
    *,
    org_markers: Sequence[str] = (),
    addr_markers: Sequence[str] = (),
    doc_markers: Sequence[str] = (),
) -> str:
    """Computes SHA-256 `K_schema` strictly excluding `address/1` and numeric literals."""
    h = hashlib.sha256()
    h.update(b"k-schema/2")
    for hp in header_paths:
        clean = delexicalize_tokens(
            hp,
            org_markers=org_markers,
            addr_markers=addr_markers,
            doc_markers=doc_markers,
        )
        h.update(b"\x1e")
        h.update(clean.encode("utf-8"))
    h.update(b"\x1d")
    for ct in col_types:
        h.update(b"\x1e")
        h.update(ct.strip().casefold().encode("utf-8"))
    return h.hexdigest()


@dataclass(frozen=True)
class SchemaCacheEntry:
    module_id: str
    schema_version: str
    k_schema: str
    mapping: dict[str, Any]
    decimal_validated: bool
    gate_epoch: int
    max_retries: int = SCHEMA_INDUCTION_MAX_RETRIES


class SchemaInductionCache:
    """In-memory O(1) cache keyed by `(module_id, schema_version, k_schema)`."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str, str], SchemaCacheEntry] = {}
        self.hits = 0
        self.misses = 0

    def get(self, module_id: str, schema_version: str, k_schema: str) -> SchemaCacheEntry | None:
        entry = self._entries.get((module_id, schema_version, k_schema))
        if entry is not None:
            self.hits += 1
        else:
            self.misses += 1
        return entry

    def put(
        self,
        module_id: str,
        schema_version: str,
        k_schema: str,
        mapping: Mapping[str, Any],
        *,
        decimal_validated: bool,
        gate_epoch: int = 1,
        max_retries: int = SCHEMA_INDUCTION_MAX_RETRIES,
    ) -> SchemaCacheEntry:
        if not decimal_validated:
            raise ValueError("schema_cache_requires_decimal_validation")
        if max_retries != SCHEMA_INDUCTION_MAX_RETRIES:
            raise ValueError("schema_cache_requires_zero_retries")
        if len(k_schema) != 64:
            raise ValueError("invalid_k_schema_digest")
        if gate_epoch < 1:
            raise ValueError("invalid_gate_epoch")
        entry = SchemaCacheEntry(
            module_id=module_id,
            schema_version=schema_version,
            k_schema=k_schema,
            mapping=dict(mapping),
            decimal_validated=True,
            gate_epoch=int(gate_epoch),
            max_retries=0,
        )
        self._entries[(module_id, schema_version, k_schema)] = entry
        return entry

    def invalidate_before_epoch(self, min_epoch: int) -> int:
        stale = [k for k, v in self._entries.items() if v.gate_epoch < min_epoch]
        for k in stale:
            del self._entries[k]
        return len(stale)

    def __len__(self) -> int:
        return len(self._entries)
