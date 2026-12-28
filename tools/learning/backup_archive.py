"""Deterministic, hardened tar.gz archive I/O and manifest schema validation for learning backups."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import posixpath
import tarfile
from collections.abc import Mapping, Sequence
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

import jsonschema

from ops.scratch import Scratch

MANIFEST_NAME = "backup-manifest.json"
MANIFEST_SCHEMA_ID = "learning-backup-manifest/1"
_ROOT = Path(__file__).resolve().parents[2]
_MANIFEST_SCHEMA_PATH = _ROOT / "schemas/learning/v1/backup-manifest.json"
_CHUNK_BYTES = 1 << 20


@lru_cache(maxsize=1)
def _manifest_validator() -> jsonschema.Draft202012Validator:
    schema = json.loads(_MANIFEST_SCHEMA_PATH.read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


def validate_backup_manifest(manifest: Mapping[str, Any]) -> None:
    """Validate manifest strictly against `schemas/learning/v1/backup-manifest.json`."""
    if not isinstance(manifest, Mapping):
        raise ValueError("backup_manifest_not_object")
    errors = list(_manifest_validator().iter_errors(dict(manifest)))
    if errors:
        raise ValueError(f"backup_manifest_invalid:{errors[0].message}")


def validate_member_path(name: str) -> str:
    """Reject ZipSlip, absolute paths, backslashes, NUL bytes, and empty segments."""
    if not name or "\x00" in name or "\\" in name:
        raise ValueError(f"unsafe_archive_path:{name!r}")
    if name.startswith("/") or name.startswith("~"):
        raise ValueError(f"absolute_archive_path:{name!r}")
    normalized = posixpath.normpath(name)
    parts = PurePosixPath(normalized).parts
    if normalized in ("", ".", "..") or ".." in parts or any(p == "" for p in parts):
        raise ValueError(f"path_traversal_blocked:{name!r}")
    return normalized


def compute_item_digest(file_entries: Sequence[Mapping[str, Any]]) -> str:
    """Compute deterministic aggregate SHA-256 over a sorted sequence of `(path, bytes, sha256)` entries."""
    digest = hashlib.sha256()
    for entry in sorted(file_entries, key=lambda e: str(e["path"])):
        line = f"{entry['path']}\0{entry['bytes']}\0{entry['sha256']}\n"
        digest.update(line.encode("utf-8"))
    return digest.hexdigest()


def write_deterministic_tar_gz(
    out_path: Path,
    manifest: Mapping[str, Any],
    staged_files: Sequence[tuple[str, Path]],
) -> None:
    """Write a deterministic `tar.gz` via `ops.scratch.Scratch` and atomically place at `out_path`."""
    validate_backup_manifest(manifest)
    manifest_bytes = (json.dumps(dict(manifest), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    with Scratch() as tmp:
        stage_archive = Path(tmp) / "backup.tar.gz"
        with stage_archive.open("wb") as raw_fh:
            with (
                gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, mtime=0) as gz_fh,
                tarfile.open(fileobj=gz_fh, mode="w", format=tarfile.PAX_FORMAT) as tf,
            ):
                man_info = tarfile.TarInfo(name=MANIFEST_NAME)
                man_info.size = len(manifest_bytes)
                man_info.mtime = 0
                man_info.mode = 0o644
                man_info.uid = 0
                man_info.gid = 0
                man_info.uname = ""
                man_info.gname = ""
                tf.addfile(man_info, io.BytesIO(manifest_bytes))

                for rel_name, src_path in sorted(staged_files, key=lambda pair: pair[0]):
                    safe_rel = validate_member_path(rel_name)
                    if safe_rel == MANIFEST_NAME:
                        raise ValueError("duplicate_manifest_entry")
                    info = tarfile.TarInfo(name=safe_rel)
                    info.size = src_path.stat().st_size
                    info.mtime = 0
                    info.mode = 0o644
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    with src_path.open("rb") as src_fh:
                        tf.addfile(info, src_fh)
            raw_fh.flush()
            os.fsync(raw_fh.fileno())
        tmp_dest = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            with stage_archive.open("rb") as src, tmp_dest.open("wb") as dst:
                while chunk := src.read(_CHUNK_BYTES):
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
            os.replace(tmp_dest, target)
        except BaseException:
            tmp_dest.unlink(missing_ok=True)
            raise


def _check_member_safety(member: tarfile.TarInfo) -> str:
    if member.issym() or member.islnk():
        raise ValueError(f"archive_symlink_forbidden:{member.name}")
    if not (member.isreg() or member.isdir()):
        raise ValueError(f"archive_special_file_forbidden:{member.name}")
    return validate_member_path(member.name)


def _stream_member_hash(
    tf: tarfile.TarFile,
    member: tarfile.TarInfo,
    *,
    dest_file: Path | None,
    remaining_bytes: int,
) -> tuple[int, str]:
    stream = tf.extractfile(member)
    if stream is None:
        raise ValueError(f"unreadable_archive_member:{member.name}")
    digest = hashlib.sha256()
    written = 0
    if dest_file is not None:
        dest_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    out_fh = dest_file.open("wb") if dest_file is not None else None
    try:
        while chunk := stream.read(_CHUNK_BYTES):
            written += len(chunk)
            if written > remaining_bytes:
                raise ValueError("archive_bomb_bytes_limit_exceeded")
            digest.update(chunk)
            if out_fh is not None:
                out_fh.write(chunk)
    finally:
        stream.close()
        if out_fh is not None:
            out_fh.close()
    return written, digest.hexdigest()


def _verify_manifest_consistency(
    manifest: Mapping[str, Any],
    actual_files: Mapping[str, tuple[int, str]],
) -> None:
    validate_backup_manifest(manifest)
    listed: dict[str, tuple[int, str]] = {}
    for entry in manifest["files"]:
        rel = validate_member_path(str(entry["path"]))
        if rel in listed:
            raise ValueError(f"duplicate_manifest_file:{rel}")
        listed[rel] = (int(entry["bytes"]), str(entry["sha256"]))

    if set(actual_files) != set(listed):
        extra = sorted(set(actual_files) - set(listed))
        missing = sorted(set(listed) - set(actual_files))
        if extra:
            raise ValueError(f"unlisted_archive_files:{extra[:5]}")
        raise ValueError(f"missing_archive_files:{missing[:5]}")

    for rel, expected in listed.items():
        actual = actual_files[rel]
        if actual[0] != expected[0]:
            raise ValueError(f"archive_size_mismatch:{rel}")
        if actual[1] != expected[1]:
            raise ValueError(f"archive_sha256_mismatch:{rel}")

    for item in manifest["items"]:
        prefix = validate_member_path(str(item["path"]))
        matched_pairs = [
            (p, sz, dg) for p, (sz, dg) in actual_files.items() if p == prefix or p.startswith(f"{prefix}/")
        ]
        matching = [{"path": p, "bytes": sz, "sha256": dg} for p, sz, dg in matched_pairs]
        if len(matching) != int(item["file_count"]):
            raise ValueError(f"item_file_count_mismatch:{item['path']}")
        if sum(sz for _p, sz, _dg in matched_pairs) != int(item["bytes"]):
            raise ValueError(f"item_bytes_mismatch:{item['path']}")
        if compute_item_digest(matching) != str(item["sha256"]):
            raise ValueError(f"item_sha256_mismatch:{item['path']}")


def read_and_verify_archive(
    archive_path: Path,
    *,
    extract_dir: Path | None = None,
    max_files: int = 50_000,
    max_uncompressed_bytes: int = 4 * 1024 * 1024 * 1024,
) -> tuple[dict[str, Any], dict[str, tuple[int, str]]]:
    """Read, security-check, optionally extract into `extract_dir`, and SHA-256 verify archive."""
    src = Path(archive_path)
    if src.is_symlink() or not src.is_file():
        raise ValueError(f"invalid_archive_path:{src}")
    if extract_dir is not None:
        extract_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        extract_root = extract_dir.resolve()
    else:
        extract_root = None

    manifest_raw: bytes | None = None
    actual_files: dict[str, tuple[int, str]] = {}
    file_count = 0
    total_bytes = 0
    seen_names: set[str] = set()

    with tarfile.open(src, mode="r:gz") as tf:
        for member in tf:
            safe_rel = _check_member_safety(member)
            if member.isdir():
                continue
            if safe_rel in seen_names:
                raise ValueError(f"duplicate_archive_member:{safe_rel}")
            seen_names.add(safe_rel)
            file_count += 1
            if file_count > max_files:
                raise ValueError("archive_bomb_files_limit_exceeded")
            if safe_rel == MANIFEST_NAME:
                if member.size > 64 * 1024 * 1024:
                    raise ValueError("manifest_too_large")
                stream = tf.extractfile(member)
                if stream is None:
                    raise ValueError("unreadable_manifest")
                with stream:
                    manifest_raw = stream.read(64 * 1024 * 1024 + 1)
                if len(manifest_raw) > 64 * 1024 * 1024:
                    raise ValueError("manifest_too_large")
                total_bytes += len(manifest_raw)
                continue
            dest_file = (extract_root / safe_rel) if extract_root is not None else None
            if (
                dest_file is not None
                and extract_root is not None
                and not dest_file.resolve().is_relative_to(extract_root)
            ):
                raise ValueError(f"path_traversal_blocked:{safe_rel}")
            written, digest = _stream_member_hash(
                tf,
                member,
                dest_file=dest_file,
                remaining_bytes=max_uncompressed_bytes - total_bytes,
            )
            total_bytes += written
            actual_files[safe_rel] = (written, digest)

    if manifest_raw is None:
        raise ValueError("missing_backup_manifest")
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"corrupt_backup_manifest:{exc}") from exc
    _verify_manifest_consistency(manifest, actual_files)
    return manifest, actual_files
