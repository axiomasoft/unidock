"""3-level RouteIdentityMonitor: wire/SoM/token gate, 4-channel CUSUM, and Visual-KBF e-process.

Operates strictly with max_retries=0 and fail-closed quarantine without hidden failover.
"""

from __future__ import annotations

import hashlib
import io
import math
import random
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from adapters.providers.billing import _usd8
from adapters.providers.protocol import core_parse_decimal

if TYPE_CHECKING:
    from PIL import Image

_GEMINI_MEDIA_TOKENS = {
    "low": 280,
    "medium": 560,
    "high": 1120,
    "ultra_high": 2240,
}

# Multiplier in basis points of 100 (integer ceil math, zero float billing drift).
_OPENAI_MULTIPLIER_PCT = {
    "openai_gpt5": 120,
    "openai_gpt5_mini": 120,
    "openai_gpt5_nano": 150,
    "openai_gpt4_1_mini": 162,
    "openai_gpt4_1_nano": 246,
    "openai_o4_mini": 172,
}


def estimate_image_tokens(
    width: int,
    height: int,
    *,
    family: str,
    media_resolution: str = "medium",
) -> int:
    """Estimate input visual tokens from pixel geometry using family-specific patch rules."""
    w = int(width)
    h = int(height)
    if w <= 0 or h <= 0:
        raise ValueError("invalid_image_dimensions")
    fam = family.strip().lower()
    if fam == "gemini":
        if media_resolution not in _GEMINI_MEDIA_TOKENS:
            raise ValueError(f"invalid_media_resolution:{media_resolution}")
        return _GEMINI_MEDIA_TOKENS[media_resolution]
    if fam in ("qwen3", "qwen3_vl"):
        return ((w + 31) // 32) * ((h + 31) // 32)
    if fam in ("qwen2_5", "qwen2_5_vl"):
        return ((w + 27) // 28) * ((h + 27) // 28)
    if fam == "claude":
        scale = min(1.0, 1568 / max(w, h))
        sw = max(1, int(math.floor(w * scale)))
        sh = max(1, int(math.floor(h * scale)))
        return min(1568, ((sw + 27) // 28) * ((sh + 27) // 28))
    if fam == "paddle_ocr_vl":
        return min(2048, ((w + 27) // 28) * ((h + 27) // 28))
    if fam in _OPENAI_MULTIPLIER_PCT:
        patches = ((w + 31) // 32) * ((h + 31) // 32)
        capped = min(1536, patches)
        mult = _OPENAI_MULTIPLIER_PCT[fam]
        return (capped * mult + 99) // 100
    raise ValueError(f"unsupported_token_family:{family}")


def validate_som_bijection(
    expected_ids: Sequence[str],
    returned_ids: Sequence[str],
) -> tuple[bool, str | None]:
    """Verify returned SoM slot_id list is an exact bijection with expected IDs."""
    exp = list(expected_ids)
    ret = list(returned_ids)
    if len(set(ret)) != len(ret):
        return False, "duplicate_som_slot_id"
    exp_set = set(exp)
    ret_set = set(ret)
    if ret_set != exp_set:
        missing = sorted(exp_set - ret_set)
        extra = sorted(ret_set - exp_set)
        if missing and extra:
            return False, "som_slot_mismatch"
        if missing:
            return False, "missing_som_slot_id"
        return False, "extra_som_slot_id"
    return True, None


def validate_token_footprint(
    observed_input_tokens: int,
    expected_input_tokens: int,
    *,
    tolerance_pct: Decimal = Decimal("0.08"),
) -> tuple[bool, Decimal]:
    """Check |obs - exp| / exp <= tolerance_pct using exact Decimal arithmetic."""
    if type(observed_input_tokens) is not int or type(expected_input_tokens) is not int:
        raise TypeError("tokens_must_be_int")
    if observed_input_tokens < 0 or expected_input_tokens <= 0:
        raise ValueError("invalid_token_counts")
    drift = abs(Decimal(observed_input_tokens) - Decimal(expected_input_tokens)) / Decimal(expected_input_tokens)
    return drift <= tolerance_pct, drift


@dataclass
class CusumChannel:
    """One-sided tabular CUSUM detector: S_t = max(0, S_{t-1} + (x_t - mu0)/sigma0 - k)."""

    name: str
    mu0: float = 0.0
    sigma0: float = 1.0
    k: float = 0.5
    h: float = 5.0
    stat: float = 0.0
    tripped: bool = False

    def __post_init__(self) -> None:
        if self.sigma0 <= 0 or not math.isfinite(self.sigma0):
            raise ValueError(f"invalid_sigma0:{self.name}")
        if self.k < 0 or self.h <= 0:
            raise ValueError(f"invalid_cusum_params:{self.name}")

    def update(self, value: float) -> bool:
        z = (float(value) - self.mu0) / self.sigma0
        self.stat = max(0.0, self.stat + z - self.k)
        if self.stat >= self.h:
            self.tripped = True
        return self.tripped


@dataclass(frozen=True)
class VisualKbfProbe:
    probe_id: str
    png_bytes: bytes
    expected_state: str  # "present" | "empty" | "absent"
    expected_lexeme: str | None
    expected_decimal: Decimal | None
    kind: str  # "sharp_number" | "negative_number" | "blank" | "noise"


class VisualKbfGenerator:
    """Deterministic offline generator of synthetic Visual-KBF canary probes."""

    def __init__(self, *, seed: int = 42, dpi: int = 400) -> None:
        self.rng = random.Random(seed)  # noqa: S311 - deterministic synthetic probe generator
        self.dpi = dpi

    def _render_png(self, img: Image.Image) -> bytes:
        buf = io.BytesIO()
        img.save(buf, format="PNG", dpi=(self.dpi, self.dpi))
        return buf.getvalue()

    def build_batch(self, count: int = 4) -> list[VisualKbfProbe]:
        if count <= 0:
            raise ValueError("probe_count_must_be_positive")
        kinds = ("sharp_number", "negative_number", "blank", "noise")
        probes: list[VisualKbfProbe] = []
        for idx in range(count):
            kind = kinds[idx % len(kinds)]
            from PIL import Image, ImageDraw

            img = Image.new("RGB", (256, 112), "#FFFFFF")
            draw = ImageDraw.Draw(img)
            if kind == "sharp_number":
                whole = self.rng.randint(10, 999)
                frac = self.rng.randint(10, 99)
                lexeme = f"{whole},{frac}"
                draw.text((48, 46), lexeme, fill="#111827")
                expected_state = "present"
                expected_dec = core_parse_decimal(lexeme)
            elif kind == "negative_number":
                whole = self.rng.randint(10, 999)
                frac = self.rng.randint(10, 99)
                lexeme = f"-{whole},{frac}"
                draw.text((42, 46), lexeme, fill="#111827")
                expected_state = "present"
                expected_dec = core_parse_decimal(lexeme)
            elif kind == "blank":
                lexeme = None
                expected_state = "empty"
                expected_dec = None
            else:
                # Deterministic pseudo-Gaussian speckle noise resembling empty/noisy scan crop.
                px = img.load()
                if px is None:
                    raise RuntimeError("pil_pixel_access_unavailable")
                for x in range(img.width):
                    for y in range(img.height):
                        val = max(0, min(255, int(self.rng.gauss(215, 22))))
                        px[x, y] = (val, val, val)
                lexeme = None
                expected_state = "empty"
                expected_dec = None
            png = self._render_png(img)
            probe_id = hashlib.sha256(png).hexdigest()[:16]
            probes.append(
                VisualKbfProbe(
                    probe_id=probe_id,
                    png_bytes=png,
                    expected_state=expected_state,
                    expected_lexeme=lexeme,
                    expected_decimal=expected_dec,
                    kind=kind,
                )
            )
        return probes


class CanaryBudgetGuard:
    """Caps asynchronous Visual-KBF canary spend at 1.0-1.5% of total document budget."""

    def __init__(self, total_budget_usd8: int, *, max_bps: int = 150) -> None:
        _usd8(total_budget_usd8, "total_budget_usd8")
        _usd8(max_bps, "max_bps")
        if total_budget_usd8 < 0 or not 0 <= max_bps <= 500:
            raise ValueError("invalid_canary_budget")
        self.total_budget_usd8 = total_budget_usd8
        self.max_bps = max_bps
        self.cap_usd8 = (total_budget_usd8 * max_bps) // 10_000
        self.spent_usd8 = 0

    def allow_spend(self, amount_usd8: int) -> bool:
        _usd8(amount_usd8, "amount_usd8")
        if amount_usd8 < 0 or self.spent_usd8 + amount_usd8 > self.cap_usd8:
            return False
        self.spent_usd8 += amount_usd8
        return True

    def remaining_usd8(self) -> int:
        return self.cap_usd8 - self.spent_usd8


@dataclass
class RouteIdentityMonitor:
    """3-level silent-substitution and drift detector for an external or local VLM route."""

    route: str
    expected_model: str | None = None
    token_tolerance_pct: Decimal = Decimal("0.08")
    p0: float = 0.02
    p1: float = 0.20
    e_thresh: float = 100.0
    cusum_k: float = 0.5
    cusum_h: float = 5.0
    gate_epoch: int = 0
    e_val: float = 1.0
    canary_count: int = 0
    quarantined: bool = False
    quarantine_reason: str | None = None
    _seen_reported_model: str | None = field(default=None, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    channels: dict[str, CusumChannel] = field(init=False)

    def __post_init__(self) -> None:
        if not (0.0 < self.p0 < self.p1 < 1.0):
            raise ValueError("invalid_e_process_rates")
        if self.e_thresh <= 1.0:
            raise ValueError("invalid_e_threshold")
        self._seen_reported_model = self.expected_model
        self.channels = {
            "wire_fail": CusumChannel("wire_fail", mu0=0.0, sigma0=0.10, k=self.cusum_k, h=self.cusum_h),
            "token_ratio_drift": CusumChannel(
                "token_ratio_drift", mu0=1.0, sigma0=0.02, k=self.cusum_k, h=self.cusum_h
            ),
            "self_inconsistency": CusumChannel(
                "self_inconsistency", mu0=0.0, sigma0=0.05, k=self.cusum_k, h=self.cusum_h
            ),
            "ocr_disagree_shift": CusumChannel(
                "ocr_disagree_shift", mu0=0.05, sigma0=0.05, k=self.cusum_k, h=self.cusum_h
            ),
        }

    def _trip_quarantine(self, reason: str) -> None:
        if not self.quarantined:
            self.quarantined = True
            self.quarantine_reason = reason
            self.gate_epoch += 1

    def is_quarantined(self, route_key: str) -> bool:
        """Return True iff this monitor covers `route_key` and has tripped quarantine."""
        with self._lock:
            return self.quarantined and (self.route == "*" or route_key == self.route)

    def record_observation(self, route_key: str, provenance: Mapping[str, Any]) -> None:
        """Record an AgentFacade execution observation against this route monitor."""
        with self._lock:
            driver = provenance.get("driver")
            if self.route != "*" and route_key != self.route and driver != self.route:
                return
            if "reported_model" in provenance:
                raw_rep = provenance.get("reported_model")
                self.observe_reported_model(raw_rep if isinstance(raw_rep, str) else None)
            obs_tok = provenance.get("observed_input_tokens")
            exp_tok = provenance.get("expected_input_tokens")
            if type(obs_tok) is int and type(exp_tok) is int and exp_tok > 0:
                self.observe_token_ratio(obs_tok, exp_tok)

    def observe_reported_model(self, reported_model: str | None) -> bool:
        with self._lock:
            norm = reported_model.strip() if isinstance(reported_model, str) and reported_model.strip() else None
            if self._seen_reported_model is not None:
                if norm is None:
                    self._trip_quarantine("reported_model_disappeared")
                elif norm != self._seen_reported_model:
                    self._trip_quarantine(f"reported_model_changed:{self._seen_reported_model}->{norm}")
            elif norm is not None:
                self._seen_reported_model = norm
            return self.quarantined

    def observe_token_ratio(self, obs_tokens: int, expected_tokens: int, *, sigma: float | None = None) -> bool:
        with self._lock:
            ok, _ = validate_token_footprint(obs_tokens, expected_tokens, tolerance_pct=self.token_tolerance_pct)
            ch = self.channels["token_ratio_drift"]
            if sigma is not None:
                ch.sigma0 = sigma
            ratio = obs_tokens / expected_tokens
            if ch.update(ratio):
                self._trip_quarantine("cusum_token_ratio_drift")
            if not ok and ch.tripped:
                self._trip_quarantine("token_footprint_and_cusum_drift")
            return self.quarantined

    def observe_wire_call(
        self,
        *,
        expected_slot_ids: Sequence[str],
        returned_slot_ids: Sequence[str],
        observed_input_tokens: int | None = None,
        expected_input_tokens: int | None = None,
        schema_valid: bool = True,
        self_inconsistent_rate: float = 0.0,
        ocr_disagree_rate: float = 0.0,
        reported_model: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            bijection_ok, bijection_err = validate_som_bijection(expected_slot_ids, returned_slot_ids)
            wire_ok = bool(schema_valid) and bijection_ok
            token_ok = True
            token_drift: Decimal | None = None

            if not wire_ok:
                if self.channels["wire_fail"].update(1.0):
                    self._trip_quarantine("cusum_wire_fail")
            else:
                self.channels["wire_fail"].update(0.0)

            if observed_input_tokens is not None and expected_input_tokens is not None:
                token_ok, token_drift = validate_token_footprint(
                    observed_input_tokens, expected_input_tokens, tolerance_pct=self.token_tolerance_pct
                )
                if self.channels["token_ratio_drift"].update(observed_input_tokens / expected_input_tokens):
                    self._trip_quarantine("cusum_token_ratio_drift")

            if self.channels["self_inconsistency"].update(self_inconsistent_rate):
                self._trip_quarantine("cusum_self_inconsistency")
            if self.channels["ocr_disagree_shift"].update(ocr_disagree_rate):
                self._trip_quarantine("cusum_ocr_disagree_shift")

            self.observe_reported_model(reported_model)

            return {
                "route": self.route,
                "wire_ok": wire_ok,
                "bijection_error": bijection_err,
                "token_ok": token_ok,
                "token_drift": str(token_drift) if token_drift is not None else None,
                "quarantined": self.quarantined,
                "quarantine_reason": self.quarantine_reason,
                "lib_gate_epoch": self.gate_epoch,
                "max_retries": 0,
                "hidden_failover_allowed": False,
            }

    def observe_canary(self, mismatch: bool) -> bool:
        with self._lock:
            self.canary_count += 1
            ratio = (self.p1 / self.p0) if mismatch else ((1.0 - self.p1) / (1.0 - self.p0))
            self.e_val *= ratio
            if self.e_val >= self.e_thresh:
                self._trip_quarantine("e_process_canary_breach")
            return self.quarantined

    def quarantine_directive(self) -> dict[str, Any]:
        with self._lock:
            return {
                "route": self.route,
                "status": "quarantined" if self.quarantined else "active",
                "lib_gate_epoch": self.gate_epoch,
                "policy_action": "pol_quarantine_route" if self.quarantined else "pol_allow",
                "hidden_failover_allowed": False,
                "max_retries": 0,
                "reason": self.quarantine_reason,
                "e_val": round(self.e_val, 4),
                "canary_count": self.canary_count,
                "cusum": {name: round(ch.stat, 4) for name, ch in self.channels.items()},
            }


class RouteIdentityRegistry:
    """Thread-safe multi-route registry implementing IdentityMonitorPort across profiles/drivers."""

    def __init__(self, monitors: Sequence[RouteIdentityMonitor] = ()) -> None:
        self._lock = threading.RLock()
        self._monitors: dict[str, RouteIdentityMonitor] = {}
        for mon in monitors:
            self.register(mon)

    def register(self, monitor: RouteIdentityMonitor, *, replace: bool = False) -> None:
        with self._lock:
            if monitor.route in self._monitors and not replace:
                raise ValueError(f"duplicate_route_monitor:{monitor.route}")
            self._monitors[monitor.route] = monitor

    def get(self, route_key: str) -> RouteIdentityMonitor | None:
        with self._lock:
            return self._monitors.get(route_key)

    def get_or_create(self, route_key: str, *, expected_model: str | None = None) -> RouteIdentityMonitor:
        with self._lock:
            mon = self._monitors.get(route_key)
            if mon is None:
                mon = RouteIdentityMonitor(route_key, expected_model=expected_model)
                self._monitors[route_key] = mon
            return mon

    def is_quarantined(self, route_key: str) -> bool:
        with self._lock:
            mon = self._monitors.get(route_key)
            if mon is not None and mon.is_quarantined(route_key):
                return True
            wildcard = self._monitors.get("*")
            return wildcard is not None and wildcard.is_quarantined(route_key)

    def record_observation(self, route_key: str, provenance: Mapping[str, Any]) -> None:
        with self._lock:
            seen: set[int] = set()
            for key in (route_key, provenance.get("driver"), "*"):
                if not isinstance(key, str):
                    continue
                mon = self._monitors.get(key)
                if mon is not None and id(mon) not in seen:
                    seen.add(id(mon))
                    mon.record_observation(route_key, provenance)

    def quarantined_routes(self) -> frozenset[str]:
        with self._lock:
            return frozenset(k for k, m in self._monitors.items() if m.quarantined)
