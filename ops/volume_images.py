"""Verified Docker image archive export/load helpers for clean-node backups (manifest v2)."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

MANIFEST_VERSION_V1 = 1
MANIFEST_VERSION_V2 = 2
IMAGES_SUBDIR = "images"

_ARCHIVE_REL_RE = re.compile(r"^images/[a-z0-9][a-z0-9_-]{0,120}\.tar$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_IMAGE_REF_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_./:-]{0,255}$")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9_-]+")
_HEX_RE = re.compile(r"[0-9a-f]+")

DockerFn = Callable[..., subprocess.CompletedProcess[bytes]]
DigestFn = Callable[[Path], str]
InspectImagesFn = Callable[[], list[str]]


@dataclass(frozen=True)
class VerifiedImageArchive:
    """Validated manifest v2 image archive entry bound to a safe on-disk path."""

    image_ref: str
    image_id: str
    rel_path: str
    path: Path
    sha256: str
    size_bytes: int


def manifest_version(manifest: dict[str, object]) -> int:
    """Return validated backup manifest version (1 for legacy manifests without version)."""
    raw_version = manifest.get("version")
    if raw_version is None:
        if "image_archives" in manifest:
            raise ValueError("unsupported backup manifest: image_archives requires version 2")
        return MANIFEST_VERSION_V1
    if isinstance(raw_version, bool) or not isinstance(raw_version, int):
        raise ValueError(f"invalid backup manifest version: {raw_version!r}")
    if raw_version == MANIFEST_VERSION_V1:
        if "image_archives" in manifest:
            raise ValueError("unsupported backup manifest: image_archives requires version 2")
        return MANIFEST_VERSION_V1
    if raw_version == MANIFEST_VERSION_V2:
        return MANIFEST_VERSION_V2
    raise ValueError(f"unsupported backup manifest version: {raw_version!r}")


def _validate_image_id(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid image_id in backup manifest")
    cleaned = value.strip()
    if not cleaned or cleaned != value or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("invalid image_id in backup manifest")
    return cleaned


def _validate_image_ref(value: object) -> str:
    if not isinstance(value, str) or not _IMAGE_REF_RE.fullmatch(value):
        raise ValueError(f"invalid image_ref in backup manifest: {value!r}")
    return value


def _image_slug(image_ref: str) -> str:
    leaf = image_ref.rsplit("/", 1)[-1].split(":", 1)[0].split("@", 1)[0].lower()
    slug = _SLUG_NON_ALNUM_RE.sub("-", leaf).strip("-_")[:48]
    if not slug or not slug[0].isalnum():
        return "image"
    return slug


def _image_short_hex(image_id: str) -> str:
    body = image_id.split(":", 1)[1].lower() if image_id.startswith("sha256:") else ""
    if _HEX_RE.fullmatch(body) and len(body) >= 12:
        return body[:12]
    return hashlib.sha256(image_id.encode("utf-8")).hexdigest()[:12]


def make_archive_relpath(image_ref: str, image_id: str, *, used: set[str] | None = None) -> str:
    """Build a deterministic, traversal-safe archive relative path under ``images/``."""
    slug = _image_slug(image_ref)
    short_hex = _image_short_hex(image_id)
    candidate = f"{IMAGES_SUBDIR}/{slug}-{short_hex}.tar"
    if used is not None and candidate in used:
        suffix = 2
        while f"{IMAGES_SUBDIR}/{slug}-{short_hex}-{suffix}.tar" in used:
            suffix += 1
        candidate = f"{IMAGES_SUBDIR}/{slug}-{short_hex}-{suffix}.tar"
    if not _ARCHIVE_REL_RE.fullmatch(candidate):
        raise ValueError(f"generated unsafe archive path: {candidate!r}")
    if used is not None:
        used.add(candidate)
    return candidate


def _validate_archive_relpath(raw: object) -> str:
    if not isinstance(raw, str) or not _ARCHIVE_REL_RE.fullmatch(raw):
        raise ValueError(f"unsafe image archive path: {raw!r}")
    parts = raw.split("/")
    if len(parts) != 2 or parts[0] != IMAGES_SUBDIR or parts[1] in ("", ".", ".."):
        raise ValueError(f"unsafe image archive path: {raw!r}")
    return raw


def _resolve_archive_file(backup_dir: Path, rel_path: str) -> tuple[Path, os.stat_result]:
    rel = _validate_archive_relpath(rel_path)
    images_dir = backup_dir / IMAGES_SUBDIR
    if images_dir.is_symlink():
        raise ValueError(f"symlink image archive directory forbidden: {rel}")
    if not images_dir.is_dir():
        raise ValueError(f"missing image archive directory: {IMAGES_SUBDIR}")
    filename = rel.split("/", 1)[1]
    archive_path = images_dir / filename
    if archive_path.is_symlink():
        raise ValueError(f"symlink image archive forbidden: {rel}")
    try:
        st = archive_path.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"missing image archive: {rel}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"image archive is not a regular file: {rel}")
    try:
        archive_path.resolve().relative_to(backup_dir.resolve())
    except ValueError as exc:
        raise ValueError(f"image archive escapes backup directory: {rel}") from exc
    return archive_path, st


def save_images(
    backup_dir: Path,
    image_refs: Sequence[str],
    image_ids: Sequence[str],
    *,
    docker_fn: DockerFn,
    digest_fn: DigestFn,
) -> list[dict[str, object]]:
    """Export Docker images into ``<backup_dir>/images/`` and return manifest v2 metadata."""
    if not image_refs or len(image_refs) != len(image_ids):
        raise ValueError("image references and image ids must be non-empty and aligned")
    images_dir = backup_dir / IMAGES_SUBDIR
    images_dir.mkdir(mode=0o700, exist_ok=False)
    used_paths: set[str] = set()
    entries: list[dict[str, object]] = []
    for raw_ref, raw_id in zip(image_refs, image_ids, strict=True):
        ref = _validate_image_ref(raw_ref)
        image_id = _validate_image_id(raw_id)
        rel_path = make_archive_relpath(ref, image_id, used=used_paths)
        archive_path = backup_dir / rel_path
        if archive_path.exists() or archive_path.is_symlink():
            raise ValueError(f"image archive target already exists: {rel_path}")
        docker_fn("save", "-o", str(archive_path), ref)
        if archive_path.is_symlink():
            raise ValueError(f"symlink image archive forbidden: {rel_path}")
        st = archive_path.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"saved image archive is not a regular file: {rel_path}")
        entries.append(
            {
                "image_ref": ref,
                "image_id": image_id,
                "archive": rel_path,
                "sha256": digest_fn(archive_path),
                "size_bytes": st.st_size,
            }
        )
    return entries


def _parse_archive_entry(
    backup_dir: Path,
    entry: object,
    *,
    seen_paths: set[str],
    digest_fn: DigestFn,
) -> VerifiedImageArchive:
    if not isinstance(entry, dict):
        raise ValueError("invalid image_archives entry in backup manifest")
    image_ref = _validate_image_ref(entry.get("image_ref"))
    image_id = _validate_image_id(entry.get("image_id"))
    rel_path = _validate_archive_relpath(entry.get("archive"))
    if rel_path in seen_paths:
        raise ValueError(f"duplicate image archive path in manifest: {rel_path}")
    seen_paths.add(rel_path)

    expected_sha = entry.get("sha256")
    if not isinstance(expected_sha, str) or not _SHA256_HEX_RE.fullmatch(expected_sha):
        raise ValueError(f"invalid image archive sha256: {rel_path}")
    expected_size = entry.get("size_bytes")
    if isinstance(expected_size, bool) or not isinstance(expected_size, int) or expected_size < 0:
        raise ValueError(f"invalid image archive size_bytes: {rel_path}")

    archive_path, st = _resolve_archive_file(backup_dir, rel_path)
    if st.st_size != expected_size:
        raise ValueError(f"image archive size mismatch: {rel_path}")
    actual_sha = digest_fn(archive_path)
    if actual_sha != expected_sha:
        raise ValueError(f"image archive checksum mismatch: {rel_path}")
    return VerifiedImageArchive(
        image_ref=image_ref,
        image_id=image_id,
        rel_path=rel_path,
        path=archive_path,
        sha256=actual_sha,
        size_bytes=st.st_size,
    )


def verify_image_archives(
    backup_dir: Path,
    manifest: dict[str, object],
    *,
    digest_fn: DigestFn,
) -> list[VerifiedImageArchive]:
    """Validate all manifest v2 image archive entries before any ``docker load`` call."""
    raw_images = manifest.get("images")
    if not isinstance(raw_images, list) or not raw_images:
        raise ValueError("backup manifest missing images list")
    expected_ids = [_validate_image_id(item) for item in raw_images]

    raw_archives = manifest.get("image_archives", [])
    if not isinstance(raw_archives, list):
        raise ValueError("manifest v2 image_archives must be a list")
    if not raw_archives:
        raise ValueError("manifest v2 missing image_archives")

    seen_paths: set[str] = set()
    verified = [
        _parse_archive_entry(backup_dir, item, seen_paths=seen_paths, digest_fn=digest_fn) for item in raw_archives
    ]
    archive_ids = [item.image_id for item in verified]
    if len(set(archive_ids)) != len(verified):
        raise ValueError("duplicate image_id in image_archives")
    if len({item.image_ref for item in verified}) != len(verified):
        raise ValueError("duplicate image_ref in image_archives")
    if archive_ids != expected_ids:
        raise ValueError("manifest v2 image_archives do not match images list")
    return verified


def _inspect_local_image_id(image_ref: str, *, docker_fn: DockerFn) -> str | None:
    # An empty successful listing means absent. Daemon and permission errors must propagate.
    res = docker_fn("image", "ls", "--quiet", "--no-trunc", image_ref, capture_output=True)
    stdout = res.stdout.decode("utf-8") if isinstance(res.stdout, bytes) else str(res.stdout)
    value = stdout.strip()
    return value or None


def ensure_images_for_restore(
    backup_dir: Path,
    manifest: dict[str, object],
    *,
    docker_fn: DockerFn,
    digest_fn: DigestFn,
    inspect_images_fn: InspectImagesFn,
    expected_refs: Sequence[str],
    verified_archives: Sequence[VerifiedImageArchive] | None = None,
) -> None:
    """Ensure exact saved Docker images exist locally (v1 check-only, v2 verify+load)."""
    version = manifest_version(manifest)
    if version == MANIFEST_VERSION_V1:
        if inspect_images_fn() != manifest.get("images"):
            raise ValueError("restore requires the saved images")
        return

    archives = (
        list(verified_archives)
        if verified_archives is not None
        else verify_image_archives(backup_dir, manifest, digest_fn=digest_fn)
    )
    refs = [item.image_ref for item in archives]
    if refs != list(expected_refs):
        raise ValueError(
            f"backup image_ref list does not match this installation: expected {list(expected_refs)}, "
            f"got {refs}. Check FS_IMAGE_TAG."
        )
    missing = []
    for item in archives:
        local_id = _inspect_local_image_id(item.image_ref, docker_fn=docker_fn)
        if local_id is None:
            missing.append(item)
        elif local_id != item.image_id:
            raise ValueError(f"image tag already in use: {item.image_ref}")
    for item in missing:
        docker_fn("load", "-i", str(item.path))
        reloaded_id = _inspect_local_image_id(item.image_ref, docker_fn=docker_fn)
        if reloaded_id != item.image_id:
            raise ValueError(
                f"loaded image id mismatch for {item.image_ref}: expected {item.image_id}, got {reloaded_id}"
            )
    if inspect_images_fn() != manifest.get("images"):
        raise ValueError("restore requires the saved images")
