"""Out-of-Git reference-snapshot/1 archive storage, SHA256SUMS, and D15 family split guards."""

from __future__ import annotations

import copy
import gzip
import hashlib
import io
import json
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import jsonschema

from adapters.common.reference_review import ReviewScope, clear_review, individual_gold
from adapters.common.review_revision import atomic_write_bytes

_ROOT = Path(__file__).resolve().parents[2]
_SCHEMA_PATH = _ROOT / "schemas/eval/v1/reference-snapshot.json"
_VALIDATOR = jsonschema.Draft202012Validator(json.loads(_SCHEMA_PATH.read_bytes()))
MAX_SNAPSHOT_UNCOMPRESSED_BYTES = 128 * 1024 * 1024
_SNAPSHOT_SUFFIXES = (".snapshot.json.gz", ".json.gz", ".json")


def snapshot_archive_root() -> Path | None:
    raw = os.environ.get("FS_REFERENCE_SNAPSHOTS")
    if raw is None:
        return None
    if not raw or not os.path.isabs(raw):
        raise ValueError("FS_REFERENCE_SNAPSHOTS must be an absolute path")
    path = Path(raw)
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"invalid FS_REFERENCE_SNAPSHOTS directory: {path}")
    return path


def validate_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    obj: dict[str, Any] = snapshot if type(snapshot) is dict else dict(snapshot)
    errors = list(_VALIDATOR.iter_errors(obj))
    if errors:
        raise ValueError(f"reference-snapshot/1 schema error: {errors[0].message}")
    return obj


def validate_family_splits(snapshots: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Fail closed if any family_id appears in more than one D15 cohort."""
    seen: dict[str, str] = {}
    counts: dict[str, int] = {"train": 0, "validation": 0, "holdout": 0}
    for snap in snapshots:
        family = str(snap["family_id"])
        cohort = str(snap["cohort"])
        if cohort not in counts:
            raise ValueError(f"invalid_cohort:{cohort}")
        prev = seen.get(family)
        if prev is not None and prev != cohort:
            raise ValueError(f"family_split_leak:{family}:{prev}!={cohort}")
        seen[family] = cohort
        counts[cohort] += 1
    return counts


def reserved_families(snapshots: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """Returns families assigned to validation or holdout cohorts (must never enter training)."""
    items = list(snapshots)
    validate_family_splits(items)
    return frozenset(str(s["family_id"]) for s in items if s.get("cohort") in ("validation", "holdout"))


def _safe_snapshot_name(snapshot_id: str) -> str:
    if (
        not snapshot_id
        or "/" in snapshot_id
        or "\\" in snapshot_id
        or "\x00" in snapshot_id
        or snapshot_id in (".", "..")
        or ".." in Path(snapshot_id).parts
    ):
        raise ValueError(f"unsafe_snapshot_id:{snapshot_id}")
    return f"{snapshot_id}.json"


def _safe_subdir(subdir: str) -> str:
    if (
        not subdir
        or "/" in subdir
        or "\\" in subdir
        or "\x00" in subdir
        or subdir in (".", "..")
        or ".." in Path(subdir).parts
    ):
        raise ValueError(f"unsafe_subdir:{subdir}")
    return subdir


def _is_snapshot_file(path: Path) -> bool:
    name = path.name
    return any(name.endswith(sfx) for sfx in _SNAPSHOT_SUFFIXES)


def _iter_snapshot_files(directory: Path, *, recursive: bool = False) -> list[Path]:
    iterator = directory.rglob("*") if recursive else directory.iterdir()
    files: list[Path] = []
    for path in iterator:
        if path.is_symlink() and _is_snapshot_file(path):
            raise ValueError(f"symlink not allowed in snapshot archive: {path}")
        if path.is_file() and _is_snapshot_file(path):
            files.append(path)
    files.sort(key=lambda p: p.relative_to(directory).as_posix())
    return files


def _decompress_snapshot_bytes(path: Path, raw: bytes) -> bytes:
    if path.name.endswith(".gz"):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                data = stream.read(MAX_SNAPSHOT_UNCOMPRESSED_BYTES + 1)
        except (gzip.BadGzipFile, EOFError, OSError) as exc:
            raise ValueError(f"corrupt_gzip_snapshot:{path}") from exc
        if len(data) > MAX_SNAPSHOT_UNCOMPRESSED_BYTES:
            raise ValueError(f"oversize_snapshot:{path}")
        return data
    return raw


def _read_snapshot_bytes(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"invalid_snapshot_file:{path}")
    return _decompress_snapshot_bytes(path, path.read_bytes())


def load_snapshot(path: Path) -> dict[str, Any]:
    return validate_snapshot(json.loads(_read_snapshot_bytes(path).decode("utf-8")))


def write_sha256sums(directory: Path, *, recursive: bool = False) -> Path:
    entries = []
    for path in _iter_snapshot_files(directory, recursive=recursive):
        if path.is_symlink():
            raise ValueError(f"symlink not allowed in snapshot archive: {path}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        rel = path.relative_to(directory).as_posix()
        entries.append(f"{digest}  {rel}")
    manifest = directory / "SHA256SUMS"
    atomic_write_bytes(manifest, ("\n".join(entries) + ("\n" if entries else "")).encode("utf-8"))
    return manifest


def _is_safe_manifest_entry(name: str, *, recursive: bool) -> bool:
    if not name or "\\" in name or "\x00" in name or name.startswith("/"):
        return False
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    return recursive or len(parts) == 1


def _verify_and_read_archive(directory: Path, *, recursive: bool = False) -> list[tuple[Path, bytes]]:
    manifest = directory / "SHA256SUMS"
    if not manifest.is_file() or manifest.is_symlink():
        raise ValueError(f"missing SHA256SUMS in {directory}")
    listed: dict[str, tuple[Path, bytes]] = {}
    root_resolved = directory.resolve()
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected, name = line.split("  ", 1)
        if not _is_safe_manifest_entry(name, recursive=recursive):
            raise ValueError(f"unsafe manifest path: {name}")
        target = directory / name
        if not target.is_file() or target.is_symlink():
            raise ValueError(f"missing snapshot file: {name}")
        resolved_target = target.resolve()
        if recursive:
            if not resolved_target.is_relative_to(root_resolved):
                raise ValueError(f"missing snapshot file: {name}")
        elif resolved_target.parent != root_resolved:
            raise ValueError(f"missing snapshot file: {name}")
        raw = target.read_bytes()
        actual = hashlib.sha256(raw).hexdigest()
        if actual != expected:
            raise ValueError(f"snapshot SHA mismatch: {name}")
        listed[name] = (target, raw)
    actual_files = {p.relative_to(directory).as_posix() for p in _iter_snapshot_files(directory, recursive=recursive)}
    if actual_files != set(listed):
        raise ValueError(f"snapshot manifest mismatch: {sorted(actual_files ^ set(listed))}")
    return [listed[name] for name in sorted(listed)]


def verify_sha256sums(directory: Path, *, recursive: bool = False) -> int:
    return len(_verify_and_read_archive(directory, recursive=recursive))


def save_snapshot(
    directory: Path,
    snapshot: Mapping[str, Any],
    *,
    update_manifest: bool = True,
    compressed: bool = False,
    subdir: str | None = None,
) -> Path:
    obj = validate_snapshot(snapshot)
    stem = _safe_snapshot_name(str(obj["snapshot_id"])).removesuffix(".json")
    filename = f"{stem}.snapshot.json.gz" if compressed else f"{stem}.json"
    dest_dir = directory
    if subdir is not None:
        safe_sub = _safe_subdir(subdir)
        dest_dir = directory / safe_sub
        if dest_dir.is_symlink():
            raise ValueError(f"symlink not allowed in snapshot archive: {dest_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / filename
    root_resolved = directory.resolve()
    if target.is_symlink() or not target.resolve().is_relative_to(root_resolved):
        raise ValueError(f"snapshot path escapes directory: {obj['snapshot_id']}")
    if compressed:
        payload = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
        atomic_write_bytes(target, gzip.compress(payload, compresslevel=9, mtime=0))
    else:
        target.write_text(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if update_manifest:
        write_sha256sums(directory, recursive=subdir is not None)
    return target


def load_archive(directory: Path, *, recursive: bool = False) -> list[dict[str, Any]]:
    verified_files = _verify_and_read_archive(directory, recursive=recursive)
    snapshots = [
        validate_snapshot(json.loads(_decompress_snapshot_bytes(path, raw).decode("utf-8")))
        for path, raw in verified_files
    ]
    validate_family_splits(snapshots)
    return snapshots


@dataclass(frozen=True)
class ModelVisaPolicy:
    """Typed policy controlling when a model-verified silver visa is accepted."""

    min_confidence: Decimal = Decimal("1.0")
    max_discrepancies: int = 0
    allowed_models: frozenset[str] = frozenset()


@dataclass(frozen=True)
class VerificationVisa:
    """Explicit verification stamp recording whether a human or model signed a document/part."""

    verifier_kind: Literal["human", "model"]
    verifier_id: str
    confidence: Decimal
    part_scope: str
    discrepancy_count: int
    verified_at: str
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verifier_kind": self.verifier_kind,
            "verifier_id": self.verifier_id,
            "confidence": f"{self.confidence.quantize(Decimal('0.0001'))}",
            "part_scope": self.part_scope,
            "discrepancy_count": self.discrepancy_count,
            "verified_at": self.verified_at,
            "notes": self.notes,
        }


def _parse_confidence(raw: Decimal | str | int) -> Decimal:
    if isinstance(raw, (bool, float)):
        raise ValueError("confidence_must_be_exact_decimal")
    try:
        value = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"invalid_confidence:{raw}") from exc
    if value < Decimal("0") or value > Decimal("1"):
        raise ValueError(f"confidence_out_of_range:{value}")
    return value


def _attach_visa(prov: dict[str, Any], visa: VerificationVisa) -> None:
    entry = visa.to_dict()
    prov["verification_visa"] = entry
    part_visas = dict(prov.get("part_visas") or {}) if isinstance(prov.get("part_visas"), Mapping) else {}
    part_visas[visa.part_scope] = entry
    prov["part_visas"] = part_visas


def stamp_model_visa(
    snapshot: Mapping[str, Any],
    *,
    model_id: str,
    confidence: Decimal | str = Decimal("1.0000"),
    part_scope: str = "document",
    notes: str = "",
    policy: ModelVisaPolicy | None = None,
) -> dict[str, Any]:
    """Attach a model-verification visa while strictly keeping status='silver' and human_verified=False."""
    eff_policy = policy or ModelVisaPolicy()
    mid = (model_id or "").strip()
    scope = (part_scope or "").strip()
    if not mid:
        raise ValueError("model_id_required")
    if not scope:
        raise ValueError("part_scope_required")
    if eff_policy.allowed_models and mid not in eff_policy.allowed_models:
        raise ValueError(f"model_not_allowed_for_visa:{mid}")
    conf = _parse_confidence(confidence)
    if conf < eff_policy.min_confidence:
        raise ValueError(f"model_visa_confidence_too_low:{conf}<{eff_policy.min_confidence}")
    obj = copy.deepcopy(validate_snapshot(snapshot))
    prov = dict(obj.get("provenance") or {})
    discs = list(prov.get("discrepancies") or [])
    if len(discs) > eff_policy.max_discrepancies:
        raise ValueError(f"model_visa_discrepancies_exceeded:{len(discs)}>{eff_policy.max_discrepancies}")
    visa = VerificationVisa(
        verifier_kind="model",
        verifier_id=mid,
        confidence=conf,
        part_scope=scope,
        discrepancy_count=len(discs),
        verified_at=datetime.now(UTC).isoformat(),
        notes=notes.strip(),
    )
    if "review_scope" in prov or prov.get("human_verified") is True:
        clear_review(prov)
    _attach_visa(prov, visa)
    prov["human_verified"] = False
    obj["status"] = "silver"
    obj["provenance"] = prov
    return validate_snapshot(obj)


def approve_snapshot(
    snapshot: Mapping[str, Any],
    *,
    reviewer: str,
    review_scope: str = ReviewScope.UNSPECIFIED,
    notes: str = "",
    allow_with_discrepancies: bool = False,
) -> dict[str, Any]:
    """Record the scope of a decision. Only individual human review can promote a reference."""
    rev = (reviewer or "").strip()
    if not rev:
        raise ValueError("human_reviewer_required")
    obj = copy.deepcopy(validate_snapshot(snapshot))
    prov = dict(obj.get("provenance") or {})
    discs = list(prov.get("discrepancies") or [])
    if discs and not allow_with_discrepancies:
        raise ValueError(f"cannot_approve_with_discrepancies:{len(discs)}")
    scope = ReviewScope(review_scope)
    if scope != ReviewScope.INDIVIDUAL and obj["status"] == "gold_verified":
        raise ValueError("cannot_replace_gold_with_unscoped_review")
    clear_review(prov)
    now_iso = datetime.now(UTC).isoformat()
    prov["reviewer"] = rev
    prov["review_scope"] = scope.value
    prov["human_verified"] = scope == ReviewScope.INDIVIDUAL
    prov["reviewed_at"] = now_iso
    if notes.strip():
        prov["review_notes"] = notes.strip()
    obj["provenance"] = prov
    if scope != ReviewScope.INDIVIDUAL:
        return validate_snapshot(obj)
    _attach_visa(
        prov,
        VerificationVisa(
            verifier_kind="human",
            verifier_id=rev,
            confidence=Decimal("1.0000"),
            part_scope="document",
            discrepancy_count=len(discs),
            verified_at=now_iso,
            notes=notes.strip(),
        ),
    )
    obj["status"] = "gold_verified"
    return validate_snapshot(obj)


def _recorded_scope(snap: Mapping[str, Any]) -> ReviewScope | None:
    prov = snap.get("provenance")
    if not isinstance(prov, Mapping):
        return None
    reviewer = prov.get("reviewer")
    if not isinstance(reviewer, str) or not reviewer.strip():
        return None
    scope = ReviewScope(prov.get("review_scope", ReviewScope.UNSPECIFIED))
    if scope == ReviewScope.INDIVIDUAL:
        return scope if individual_gold(snap) else None
    if snap.get("status") == "gold_verified":
        return scope if prov.get("human_verified") is True else None
    if "review_scope" in prov and prov.get("reviewed_at"):
        return scope
    return None


def filter_approved_gold(
    snapshots: Iterable[Mapping[str, Any]], *, review_scope: str | None = None
) -> list[dict[str, Any]]:
    """Scope filters can narrow, but cannot override, individual human approval."""
    if review_scope is not None and ReviewScope(review_scope) != ReviewScope.INDIVIDUAL:
        return []
    return [validate_snapshot(snap) for snap in snapshots if individual_gold(snap)]


def review_report(snapshots: Iterable[Mapping[str, Any]], *, recheck_per_scope: int = 0) -> dict[str, Any]:
    """Summarize approved references and pick a stable local sample of IDs for a second reviewer."""
    if type(recheck_per_scope) is not int or recheck_per_scope < 0:
        raise ValueError("invalid_recheck_count")
    rows = list(snapshots)
    validate_family_splits(rows)
    groups: dict[str, list[str]] = {scope.value: [] for scope in ReviewScope}
    seen: set[str] = set()
    historical_unspecified = 0
    for snap in rows:
        key = snap["snapshot_id"]
        if key in seen:
            raise ValueError("duplicate_snapshot_id")
        seen.add(key)
        scope = _recorded_scope(snap)
        if scope == ReviewScope.UNSPECIFIED and snap["status"] == "gold_verified":
            historical_unspecified += 1
        if scope is not None:
            groups[scope.value].append(key)

    def sample(ids: list[str]) -> list[str]:
        return sorted(ids, key=lambda key: hashlib.sha256(key.encode()).digest())[:recheck_per_scope]

    return {
        "gold_approved": len(groups[ReviewScope.INDIVIDUAL]),
        "historical_unspecified": historical_unspecified,
        "counts": {scope: len(ids) for scope, ids in groups.items()},
        "recheck": {scope: sample(ids) for scope, ids in groups.items()},
    }


def _has_valid_model_visa(snap: Mapping[str, Any], policy: ModelVisaPolicy) -> bool:
    if snap.get("status") != "silver":
        return False
    raw_prov = snap.get("provenance")
    prov = raw_prov if isinstance(raw_prov, Mapping) else {}
    raw_visa = prov.get("verification_visa")
    visa = raw_visa if isinstance(raw_visa, Mapping) else {}
    if visa.get("verifier_kind") != "model":
        return False
    model_id = str(visa.get("verifier_id") or "").strip()
    if not model_id or (policy.allowed_models and model_id not in policy.allowed_models):
        return False
    discs = list(prov.get("discrepancies") or [])
    if len(discs) > policy.max_discrepancies:
        return False
    try:
        conf = _parse_confidence(str(visa.get("confidence")))
    except ValueError:
        return False
    return conf >= policy.min_confidence


def filter_model_verified_silver(
    snapshots: Iterable[Mapping[str, Any]],
    *,
    policy: ModelVisaPolicy | None = None,
) -> list[dict[str, Any]]:
    """Return silver snapshots carrying a valid model verification visa matching policy."""
    eff_policy = policy or ModelVisaPolicy()
    return [validate_snapshot(snap) for snap in snapshots if _has_valid_model_visa(snap, eff_policy)]
