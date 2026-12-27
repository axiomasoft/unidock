"""Pure data models, typed port protocols, and extra-arg allowlists for the provider layer."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import io
from pathlib import Path
import re
from typing import Any, Protocol, runtime_checkable

_API_KEY_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
VALID_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})


@dataclass(frozen=True)
class ExtraFlagPolicy:
    """Strict allowlist of non-security extra CLI flags permitted per driver."""

    boolean_flags: frozenset[str] = frozenset()
    value_flags: Mapping[str, frozenset[str]] = field(default_factory=dict)


DRIVER_EXTRA_FLAG_POLICIES: Mapping[str, ExtraFlagPolicy] = {
    "agy": ExtraFlagPolicy(boolean_flags=frozenset({"--verbose", "--debug", "--no-color"})),
    "codex": ExtraFlagPolicy(
        boolean_flags=frozenset({"--verbose", "--debug"}),
        value_flags={"--color": frozenset({"never", "auto", "always"})},
    ),
}


def validate_extra_args(driver: str, extra_args: Sequence[str]) -> bool:
    """Return True iff every token in `extra_args` is strictly allowlisted for `driver`."""
    if not extra_args:
        return True
    policy = DRIVER_EXTRA_FLAG_POLICIES.get(driver)
    if policy is None:
        return False
    idx = 0
    total = len(extra_args)
    while idx < total:
        tok = extra_args[idx]
        if not isinstance(tok, str) or not tok.startswith("-"):
            return False
        if "=" in tok:
            flag, val = tok.split("=", 1)
            allowed_vals = policy.value_flags.get(flag)
            if allowed_vals is None or val not in allowed_vals:
                return False
            idx += 1
        elif tok in policy.boolean_flags:
            idx += 1
        elif tok in policy.value_flags:
            if idx + 1 >= total or extra_args[idx + 1] not in policy.value_flags[tok]:
                return False
            idx += 2
        else:
            return False
    return True


class PrivacyTier(str, Enum):
    LOCAL_OFFLINE = "local_offline"
    CLI_SANDBOX = "cli_sandbox"
    EXTERNAL_HTTPS = "external_https"

    def rank(self) -> int:
        return {
            PrivacyTier.LOCAL_OFFLINE: 0,
            PrivacyTier.CLI_SANDBOX: 1,
            PrivacyTier.EXTERNAL_HTTPS: 2,
        }[self]


class CostTier(str, Enum):
    FREE_LOCAL = "free_local"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"

    def rank(self) -> int:
        return {
            CostTier.FREE_LOCAL: 0,
            CostTier.LOW: 1,
            CostTier.MEDIUM: 2,
            CostTier.HIGH: 3,
        }[self]


class AgentKind(str, Enum):
    CLI = "cli"
    HTTP = "http"
    LOCAL_GPU = "local_gpu"


class AvailabilityState(str, Enum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    MISCONFIGURED = "misconfigured"
    FORBIDDEN = "forbidden"


@dataclass(frozen=True)
class AvailabilityStatus:
    """Typed driver availability outcome used by AgentRouter without driver-specific string sets."""

    available: bool
    state: AvailabilityState = AvailabilityState.AVAILABLE
    reason: str | None = None

    @classmethod
    def ok(cls) -> "AvailabilityStatus":
        return cls(available=True, state=AvailabilityState.AVAILABLE, reason=None)

    @classmethod
    def unavailable(cls, reason: str) -> "AvailabilityStatus":
        return cls(available=False, state=AvailabilityState.UNAVAILABLE, reason=reason)

    @classmethod
    def misconfigured(cls, reason: str) -> "AvailabilityStatus":
        return cls(available=False, state=AvailabilityState.MISCONFIGURED, reason=reason)

    @classmethod
    def forbidden(cls, reason: str) -> "AvailabilityStatus":
        return cls(available=False, state=AvailabilityState.FORBIDDEN, reason=reason)


@runtime_checkable
class IdentityMonitorPort(Protocol):
    """Explicit fail-closed contract between AgentRouter/AgentFacade and identity monitors."""

    def is_quarantined(self, route_key: str) -> bool: ...

    def record_observation(self, route_key: str, provenance: Mapping[str, Any]) -> None: ...


@runtime_checkable
class BudgetWalletPort(Protocol):
    """Explicit fail-closed contract between AgentFacade and USD-8 budget wallets."""

    def reserve(self, attempt_id: str, amount_usd8: int, *, pool: str = "primary") -> bool: ...

    def freeze(self, attempt_id: str, *, reason: str = "unknown_outcome") -> None: ...

    def settle(self, attempt_id: str, actual_usd8: int) -> int: ...

    def release(self, attempt_id: str, *, reason: str = "pre_dispatch_cancel") -> int: ...


@dataclass(frozen=True)
class InputLimits:
    max_image_bytes: int = 4 * 1024 * 1024
    max_image_pixels: int = 8_000_000
    max_dpi: int = 300
    supports_direct_pdf: bool = False
    supports_multi_image: bool = True
    max_output_bytes: int = 262_144

    def __post_init__(self) -> None:
        if self.max_image_bytes < 1024 or self.max_image_pixels < 1024 or self.max_output_bytes < 1024:
            raise ValueError("invalid_input_limits")
        if not (72 <= self.max_dpi <= 600):
            raise ValueError(f"invalid_max_dpi:{self.max_dpi}")


@dataclass(frozen=True)
class AgentProfile:
    profile_id: str
    driver: str
    kind: str
    enabled: bool = False
    model: str = ""
    model_family: str = ""
    effort: str | None = None
    capabilities: tuple[str, ...] = ()
    input_limits: InputLimits = field(default_factory=InputLimits)
    privacy_tier: str = PrivacyTier.CLI_SANDBOX.value
    priority: int = 50
    cost_tier: str = CostTier.MEDIUM.value
    timeout_s: float = 120.0
    max_calls_per_run: int = 16
    memory_limit_mb: int = 0
    auth_home: str | None = None
    endpoint: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    api_key_env: str | None = None
    binary_path: str | None = None
    extra_args: tuple[str, ...] = ()
    verify_model_identity: bool = True
    require_reported_model: bool = False

    def _validate_paths_and_args(self) -> str | None:
        if self.api_key_env is not None and not _API_KEY_ENV_RE.fullmatch(self.api_key_env):
            return "invalid_api_key_env"
        if self.auth_home is not None:
            p = Path(self.auth_home)
            if not p.is_absolute() or p.is_symlink() or not p.is_dir():
                return "invalid_auth_home"
        if self.binary_path is not None:
            bp = Path(self.binary_path)
            if not bp.is_absolute() or bp.is_symlink():
                return "unsafe_binary_path"
        if not validate_extra_args(self.driver, self.extra_args):
            return "unsafe_extra_args"
        return None

    def validate(self) -> str | None:
        if not self.enabled:
            return "disabled"
        if not self.model.strip():
            return "model_not_configured"
        if not self.model_family.strip():
            return "model_family_not_configured"
        if self.effort is not None and self.effort not in VALID_EFFORTS:
            return "invalid_effort"
        if self.kind not in {k.value for k in AgentKind}:
            return "invalid_agent_kind"
        if self.privacy_tier not in {p.value for p in PrivacyTier}:
            return "invalid_privacy_tier"
        if self.cost_tier not in {c.value for c in CostTier}:
            return "invalid_cost_tier"
        if self.timeout_s <= 0 or self.timeout_s > 600:
            return "invalid_timeout"
        if self.max_calls_per_run < 0 or self.memory_limit_mb < 0:
            return "invalid_limits"
        return self._validate_paths_and_args()


@dataclass(frozen=True)
class ImageInput:
    png_bytes: bytes
    size: tuple[int, int]
    dpi: int = 300
    label: str = "primary"

    def __post_init__(self) -> None:
        if not self.png_bytes:
            raise ValueError("empty_image_bytes")
        if self.size[0] <= 0 or self.size[1] <= 0:
            raise ValueError("invalid_image_size")


@dataclass(frozen=True)
class PdfPageInput:
    pdf_path: Path
    page_no: int
    crop_box: tuple[int, int, int, int] | None = None

    def __post_init__(self) -> None:
        if self.page_no < 1:
            raise ValueError("invalid_page_no")


@dataclass(frozen=True)
class MediaArtifact:
    """Blind-First media artifact: structurally omits OCR candidates, neighbors, and conflict cards."""

    artifact_id: str
    address: dict[str, Any]
    images: tuple[ImageInput, ...] = ()
    pdf_page: PdfPageInput | None = None
    packing_mode: str = "cell"
    slot_map: dict[str, dict[str, Any]] | None = None
    header: str | None = None
    footnotes: tuple[str, ...] = ()

    @classmethod
    def from_image_bytes(
        cls,
        png_bytes: bytes,
        *,
        size: tuple[int, int],
        address: Mapping[str, Any],
        dpi: int = 300,
        packing_mode: str = "cell",
        extra_images: tuple[ImageInput, ...] = (),
        slot_map: dict[str, dict[str, Any]] | None = None,
        header: str | None = None,
        footnotes: tuple[str, ...] = (),
        artifact_id: str | None = None,
    ) -> "MediaArtifact":
        aid = artifact_id or hashlib.sha256(png_bytes).hexdigest()[:16]
        primary = ImageInput(png_bytes=png_bytes, size=size, dpi=dpi, label="primary")
        return cls(
            artifact_id=aid,
            address=dict(address),
            images=(primary, *extra_images),
            packing_mode=packing_mode,
            slot_map=dict(slot_map) if slot_map else None,
            header=header,
            footnotes=tuple(footnotes),
        )

    @classmethod
    def from_image_path(
        cls,
        image_path: Path,
        *,
        address: Mapping[str, Any],
        dpi: int = 150,
        packing_mode: str = "full_page",
        artifact_id: str | None = None,
    ) -> "MediaArtifact":
        from PIL import Image

        with Image.open(image_path) as im:
            rgb = im.convert("RGB")
            size = rgb.size
            buf = io.BytesIO()
            rgb.save(buf, format="PNG")
            png_bytes = buf.getvalue()
        return cls.from_image_bytes(
            png_bytes,
            size=size,
            address=address,
            dpi=dpi,
            packing_mode=packing_mode,
            artifact_id=artifact_id,
        )

    @classmethod
    def from_pdf_page(
        cls,
        pdf_path: Path,
        *,
        page_no: int,
        address: Mapping[str, Any],
        packing_mode: str = "full_page",
        crop_box: tuple[int, int, int, int] | None = None,
        artifact_id: str | None = None,
    ) -> "MediaArtifact":
        p = Path(pdf_path)
        aid = artifact_id or hashlib.sha256(f"{p.name}:{page_no}:{crop_box}".encode("utf-8")).hexdigest()[:16]
        return cls(
            artifact_id=aid,
            address=dict(address),
            pdf_page=PdfPageInput(pdf_path=p, page_no=int(page_no), crop_box=crop_box),
            packing_mode=packing_mode,
        )


@dataclass(frozen=True)
class SelectionPolicy:
    preferred_profile: str | None = None
    exclude_profiles: frozenset[str] = frozenset()
    exclude_model_families: frozenset[str] = frozenset()
    max_privacy_tier: PrivacyTier | None = None
    max_cost_tier: CostTier | None = None
    require_direct_pdf: bool = False
    require_multi_image: bool = False


@dataclass(frozen=True)
class AgentProvenance:
    driver: str
    profile_id: str
    model: str
    model_family: str
    effort: str | None = None
    reported_model: str | None = None
    model_verified: bool = False
    model_identity_source: str = "cli_arg_only"
    input_sha256: str = ""
    schema_sha256: str = ""
    latency_ms: int = 0
    unit: str = "launch"
    usage: int = 1
    cost_usd8: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "driver": self.driver,
            "profile_id": self.profile_id,
            "model": self.model,
            "model_family": self.model_family,
            "effort": self.effort,
            "reported_model": self.reported_model,
            "model_verified": self.model_verified,
            "model_identity_source": self.model_identity_source,
            "input_sha256": self.input_sha256,
            "schema_sha256": self.schema_sha256,
            "latency_ms": self.latency_ms,
            "unit": self.unit,
            "usage": self.usage,
            "cost_usd8": self.cost_usd8,
        }


@dataclass(frozen=True)
class AgentResponse:
    status: str
    data: dict[str, Any] | None = None
    provenance: AgentProvenance | None = None
    gaps: tuple[str, ...] = ()
    raw_meta: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.status == "OK"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "data": self.data,
            "provenance": self.provenance.to_dict() if self.provenance else None,
            "gaps": list(self.gaps),
            "raw_meta": dict(self.raw_meta) if self.raw_meta else None,
        }
