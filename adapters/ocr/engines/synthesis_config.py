"""Runtime synthesis parameters and hard-disabled tool list (fail-closed, zero secrets)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

_ALLOWED_CODECS = frozenset({"json1", "zstd1"})
_SYNTHESIS_FIELDS = frozenset(
    {
        "block_codec",
        "ocr_dpi",
        "ocr_max_pages",
        "ocr_languages",
        "ocr_quality_threshold",
        "allow_degraded_representation",
        "max_escalations_per_page",
        "evidence_dpi",
        "budget_usd8",
        "disabled_tools",
    }
)


def parse_bool_strict(raw: str | bool) -> bool:
    if isinstance(raw, bool):
        return raw
    norm = str(raw).strip().lower()
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"invalid_bool:{raw}")


def parse_csv_tokens(raw: str) -> tuple[str, ...]:
    items: list[str] = []
    for part in raw.split(","):
        tok = part.strip()
        if tok and tok not in items:
            items.append(tok)
    return tuple(items)


@dataclass(frozen=True)
class SynthesisConfig:
    """Declarative synthesis tuning without changing reader safety ceilings."""

    block_codec: str = "zstd1"
    ocr_dpi: int = 300
    ocr_max_pages: int = 300
    ocr_languages: str = "rus+eng"
    ocr_quality_threshold: float = 0.10
    allow_degraded_representation: bool = False
    max_escalations_per_page: int = 16
    evidence_dpi: int = 300
    budget_usd8: int | None = None
    disabled_tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.block_codec not in _ALLOWED_CODECS:
            raise ValueError(f"invalid_block_codec:{self.block_codec}")
        if not (150 <= self.ocr_dpi <= 600):
            raise ValueError(f"invalid_ocr_dpi:{self.ocr_dpi}")
        if not (0 <= self.ocr_max_pages <= 2000):
            raise ValueError(f"invalid_ocr_max_pages:{self.ocr_max_pages}")
        if not (0.0 <= self.ocr_quality_threshold <= 1.0):
            raise ValueError(f"invalid_ocr_quality_threshold:{self.ocr_quality_threshold}")
        if self.max_escalations_per_page < 0:
            raise ValueError(f"invalid_max_escalations_per_page:{self.max_escalations_per_page}")
        if not (150 <= self.evidence_dpi <= 600):
            raise ValueError(f"invalid_evidence_dpi:{self.evidence_dpi}")
        if self.budget_usd8 is not None and (isinstance(self.budget_usd8, bool) or self.budget_usd8 < 0):
            raise ValueError(f"invalid_budget_usd8:{self.budget_usd8}")
        if not isinstance(self.ocr_languages, str) or not self.ocr_languages.strip():
            raise ValueError("invalid_ocr_languages")

    def is_disabled(self, tool_name: str) -> bool:
        return tool_name in self.disabled_tools

    def to_dict(self) -> dict[str, Any]:
        return {
            "block_codec": self.block_codec,
            "ocr_dpi": self.ocr_dpi,
            "ocr_max_pages": self.ocr_max_pages,
            "ocr_languages": self.ocr_languages,
            "ocr_quality_threshold": self.ocr_quality_threshold,
            "allow_degraded_representation": self.allow_degraded_representation,
            "max_escalations_per_page": self.max_escalations_per_page,
            "evidence_dpi": self.evidence_dpi,
            "budget_usd8": self.budget_usd8,
            "disabled_tools": list(self.disabled_tools),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> "SynthesisConfig":
        if not isinstance(raw, Mapping):
            raise ValueError("synthesis_config_must_be_object")
        unknown = set(raw) - _SYNTHESIS_FIELDS
        if unknown:
            raise ValueError(f"unknown_synthesis_fields:{sorted(unknown)}")
        base = cls()
        disabled_raw = raw.get("disabled_tools", base.disabled_tools)
        if not isinstance(disabled_raw, (list, tuple)) or not all(isinstance(x, str) for x in disabled_raw):
            raise ValueError("invalid_disabled_tools")
        budget_raw = raw.get("budget_usd8", base.budget_usd8)
        budget = None if budget_raw is None else int(budget_raw)
        return cls(
            block_codec=str(raw.get("block_codec", base.block_codec)),
            ocr_dpi=int(raw.get("ocr_dpi", base.ocr_dpi)),
            ocr_max_pages=int(raw.get("ocr_max_pages", base.ocr_max_pages)),
            ocr_languages=str(raw.get("ocr_languages", base.ocr_languages)),
            ocr_quality_threshold=float(raw.get("ocr_quality_threshold", base.ocr_quality_threshold)),
            allow_degraded_representation=parse_bool_strict(
                raw.get("allow_degraded_representation", base.allow_degraded_representation)
            ),
            max_escalations_per_page=int(raw.get("max_escalations_per_page", base.max_escalations_per_page)),
            evidence_dpi=int(raw.get("evidence_dpi", base.evidence_dpi)),
            budget_usd8=budget,
            disabled_tools=tuple(dict.fromkeys(x.strip() for x in disabled_raw if x.strip())),
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str], base: "SynthesisConfig | None" = None) -> "SynthesisConfig":
        cur = base if base is not None else cls()
        budget = cur.budget_usd8
        if "FS_SYNTHESIS_BUDGET_USD8" in env:
            raw_b = env["FS_SYNTHESIS_BUDGET_USD8"].strip()
            budget = int(raw_b) if raw_b else None
        return replace(
            cur,
            block_codec=env["FS_BLOCK_CODEC"].strip() if "FS_BLOCK_CODEC" in env else cur.block_codec,
            ocr_dpi=int(env["FS_OCR_DPI"]) if env.get("FS_OCR_DPI", "").strip() else cur.ocr_dpi,
            ocr_max_pages=int(env["FS_OCR_MAX_PAGES"])
            if env.get("FS_OCR_MAX_PAGES", "").strip()
            else cur.ocr_max_pages,
            ocr_languages=env["FS_OCR_LANGUAGES"].strip()
            if env.get("FS_OCR_LANGUAGES", "").strip()
            else cur.ocr_languages,
            ocr_quality_threshold=float(env["FS_OCR_QUALITY_THRESHOLD"])
            if env.get("FS_OCR_QUALITY_THRESHOLD", "").strip()
            else cur.ocr_quality_threshold,
            allow_degraded_representation=parse_bool_strict(env["FS_ALLOW_DEGRADED_REPRESENTATION"])
            if "FS_ALLOW_DEGRADED_REPRESENTATION" in env
            else cur.allow_degraded_representation,
            max_escalations_per_page=int(env["FS_MAX_ESCALATIONS_PER_PAGE"])
            if env.get("FS_MAX_ESCALATIONS_PER_PAGE", "").strip()
            else cur.max_escalations_per_page,
            evidence_dpi=int(env["FS_EVIDENCE_DPI"])
            if env.get("FS_EVIDENCE_DPI", "").strip()
            else cur.evidence_dpi,
            budget_usd8=budget,
            disabled_tools=parse_csv_tokens(env["FS_DISABLED_TOOLS"])
            if "FS_DISABLED_TOOLS" in env
            else cur.disabled_tools,
        )
