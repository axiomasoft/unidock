"""Multivolume archive detection and hardened member-name/zip-bomb/duplicate policies (stdlib only)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import io
from pathlib import Path
import re
import stat
import unicodedata
import zipfile

ZIP_SPLIT_MAGIC = b"PK\x07\x08"
RAR4_MAGIC = b"Rar!\x1a\x07\x00"
RAR5_MAGIC = b"Rar!\x1a\x07\x01\x00"
SEVENZ_MAGIC = b"7z\xbc\xaf\x27\x1c"

_PATTERNS = (
    ("zip_split", re.compile(r"^(?P<base>.+)\.z(?P<vol>\d{2,5})$", re.I)),
    ("zip_split", re.compile(r"^(?P<base>.+\.zip)\.(?P<vol>\d{3,5})$", re.I)),
    ("rar_part", re.compile(r"^(?P<base>.+)\.part(?P<vol>\d{1,5})\.rar$", re.I)),
    ("rar_legacy", re.compile(r"^(?P<base>.+)\.r(?P<vol>\d{2,5})$", re.I)),
    ("7z_split", re.compile(r"^(?P<base>.+\.7z)\.(?P<vol>\d{3,5})$", re.I)),
    ("generic_split", re.compile(r"^(?P<base>.+)\.(?P<vol>\d{3,5})$", re.I)),
)
_MAX_REPORTED_MISSING = 256
_DEFAULT_MAX_ENTRIES = 10_000
_DEFAULT_MAX_UNCOMPRESSED_BYTES = 256 << 20
_DEFAULT_MAX_COMPRESSION_RATIO = 100.0
_MIN_RATIO_CHECK_BYTES = 1024


@dataclass(frozen=True)
class MultivolumeInfo:
    is_multivolume: bool
    kind: str | None = None
    base_key: str | None = None
    volume_index: int | None = None

    def to_dict(self) -> dict:
        return dict(
            is_multivolume=self.is_multivolume,
            kind=self.kind,
            base_key=self.base_key,
            volume_index=self.volume_index,
        )


def _read_vint(buf: bytes, offset: int) -> tuple[int | None, int]:
    value = 0
    shift = 0
    while offset < len(buf) and shift <= 63:
        byte = buf[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, offset
        shift += 7
    return None, offset


def _rar5_is_volume(head: bytes) -> bool:
    pos = len(RAR5_MAGIC) + 4
    hdr_size, pos = _read_vint(head, pos)
    if hdr_size is None:
        return False
    hdr_type, pos = _read_vint(head, pos)
    hdr_flags, pos = _read_vint(head, pos)
    if hdr_type != 1 or hdr_flags is None:
        return False
    if hdr_flags & 0x0001:
        extra_size, pos = _read_vint(head, pos)
        if extra_size is None:
            return False
    archive_flags, _ = _read_vint(head, pos)
    return archive_flags is not None and bool(archive_flags & 0x0001)


def detect_multivolume(path: str | Path, head: bytes = b"") -> MultivolumeInfo:
    """Detect multivolume archives by filename convention or binary header flags."""
    p = Path(path)
    name = p.name
    parent = str(p.parent) if str(p.parent) != "." else ""
    for kind, pattern in _PATTERNS:
        m = pattern.fullmatch(name)
        if m:
            base = f"{parent}/{m['base']}" if parent else m["base"]
            return MultivolumeInfo(True, kind, base.casefold(), int(m["vol"]))
    if head.startswith(ZIP_SPLIT_MAGIC):
        return MultivolumeInfo(True, "zip_split_magic", str(p).casefold(), None)
    if head.startswith(RAR4_MAGIC) and len(head) >= 12:
        flags = int.from_bytes(head[10:12], "little")
        if flags & 0x0001:
            return MultivolumeInfo(True, "rar4_volume_flag", str(p).casefold(), None)
    if head.startswith(RAR5_MAGIC) and len(head) >= 16 and _rar5_is_volume(head):
        return MultivolumeInfo(True, "rar5_volume_flag", str(p).casefold(), None)
    return MultivolumeInfo(False)


def _compute_missing_indices(indices: list[int], *, max_reported: int = _MAX_REPORTED_MISSING) -> tuple[list[int], int]:
    """Compute missing volume indices by scanning sorted gaps in O(len(indices) + max_reported)."""
    if not indices:
        return [], 0
    expected = 0 if indices[0] == 0 else 1
    missing: list[int] = []
    total_missing = 0
    for idx in indices:
        if idx > expected:
            gap = idx - expected
            total_missing += gap
            if len(missing) < max_reported:
                take = min(gap, max_reported - len(missing))
                missing.extend(range(expected, expected + take))
        expected = idx + 1
    return missing, total_missing


def group_multivolume_sets(paths, *, max_reported_missing: int = _MAX_REPORTED_MISSING) -> dict:
    """Group multivolume archive paths by base key and report missing volume numbers safely."""
    grouped: dict[str, list[tuple[int | None, str | None, str]]] = defaultdict(list)
    for item in paths:
        info = detect_multivolume(item)
        if info.is_multivolume and info.base_key is not None:
            grouped[info.base_key].append((info.volume_index, info.kind, str(item)))
    result: dict[str, dict] = {}
    for base_key, items in sorted(grouped.items()):
        indices = sorted({idx for idx, _, _ in items if idx is not None})
        missing, total_missing = _compute_missing_indices(indices, max_reported=max_reported_missing)
        result[base_key] = dict(
            base_key=base_key,
            kind=items[0][1],
            volumes=[name for _, _, name in sorted(items, key=lambda t: (t[0] or 0, t[2]))],
            indices=indices,
            missing_volumes=missing,
            missing_count=total_missing,
            complete=bool(indices) and total_missing == 0,
        )
    return result


def _cyrillic_score(text: str) -> int:
    common = set("оеаинтсрвлкмдпуяыьгзбчйхжшюцщэфъё")
    score = 0
    for ch in text:
        low = ch.lower()
        if low in common:
            score += 4 if ch.islower() else 2
        elif "\u2500" <= ch <= "\u257f":
            score -= 10
        elif ord(ch) > 127:
            score -= 1
    return score


def _has_bidi_or_control(name: str) -> bool:
    for ch in name:
        cp = ord(ch)
        if cp < 32 or cp == 127:
            return True
        if 0x202A <= cp <= 0x202E or 0x2066 <= cp <= 0x2069 or cp in (0x200E, 0x200F):
            return True
    return False


def _has_unsafe_path_structure(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name or _has_bidi_or_control(name):
        return True
    if len(name) >= 2 and name[1] == ":" and name[0].isascii() and name[0].isalpha():
        return True
    trimmed = name[:-1] if name.endswith("/") else name
    if not trimmed:
        return True
    parts = trimmed.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return True
    return ":" in parts[0]


def decode_member_name(raw: str | bytes, flag_bits: int) -> dict:
    """Decode ZIP member name safely with UTF-8/cp866/cp1251 handling and path/BiDi checks."""
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    utf8_flag = bool(flag_bits & 0x0800)
    encoding_guessed = False
    invalid_utf8 = False
    if utf8_flag:
        try:
            name = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            name = raw_bytes.decode("utf-8", errors="replace")
            invalid_utf8 = True
        encoding = "UTF-8"
    elif raw_bytes.isascii():
        name = raw_bytes.decode("ascii")
        encoding = "ASCII"
    else:
        c866 = raw_bytes.decode("cp866", errors="replace")
        c1251 = raw_bytes.decode("cp1251", errors="replace")
        name, encoding = (c866, "cp866") if _cyrillic_score(c866) >= _cyrillic_score(c1251) else (c1251, "cp1251")
        encoding_guessed = True
    unsafe = invalid_utf8 or _has_unsafe_path_structure(name)
    canonical = unicodedata.normalize("NFC", name).casefold()
    return dict(
        name=name,
        canonical=canonical,
        encoding=encoding,
        encoding_guessed=encoding_guessed,
        invalid_utf8=invalid_utf8,
        non_ascii=not raw_bytes.isascii(),
        raw_hex=raw_bytes.hex(),
        unsafe=unsafe,
    )


def _is_unsafe_unix_mode(external_attr: int) -> bool:
    mode = (int(external_attr) >> 16) & 0xFFFF
    fmt = stat.S_IFMT(mode)
    return fmt not in (0, stat.S_IFREG, stat.S_IFDIR)


def _is_ratio_bomb(info: zipfile.ZipInfo, max_compression_ratio: float) -> bool:
    if info.file_size < _MIN_RATIO_CHECK_BYTES:
        return False
    if info.compress_size <= 0:
        return True
    return (info.file_size / info.compress_size) > max_compression_ratio


def audit_zip_members(
    raw_bytes: bytes,
    *,
    duplicate_policy: str = "reject",
    max_entries: int = _DEFAULT_MAX_ENTRIES,
    max_total_uncompressed_bytes: int = _DEFAULT_MAX_UNCOMPRESSED_BYTES,
    max_compression_ratio: float = _DEFAULT_MAX_COMPRESSION_RATIO,
) -> dict:
    """Audit ZIP member names, Unix modes, zip-bomb bounds, duplicates, and encodings."""
    if duplicate_policy not in ("reject", "keep_first_with_gap"):
        raise ValueError(f"unsupported duplicate_policy: {duplicate_policy}")
    if raw_bytes.startswith(ZIP_SPLIT_MAGIC):
        return dict(state="multivolume", entries=[], gaps=["multivolume_archive"])
    gaps: list[str] = []
    entries: list[dict] = []
    seen: dict[str, int] = {}
    total_uncompressed = 0
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            return dict(state="rejected", entries=[], gaps=[f"zip_entry_limit_exceeded:{len(infos)}>{max_entries}"])
        for idx, info in enumerate(infos):
            raw_name = (
                info.filename.encode("utf-8")
                if info.flag_bits & 0x0800
                else info.filename.encode("cp437", errors="surrogateescape")
            )
            decoded = decode_member_name(raw_name, info.flag_bits)
            entry = dict(index=idx, **decoded)
            total_uncompressed += max(0, info.file_size)
            unsafe_mode = _is_unsafe_unix_mode(info.external_attr)
            ratio_bomb = _is_ratio_bomb(info, max_compression_ratio)
            if unsafe_mode:
                entry["unsafe"] = True
                entry["status"] = "unsafe"
                gaps.append(f"unsafe_member_mode:{idx}")
            elif ratio_bomb:
                entry["unsafe"] = True
                entry["status"] = "unsafe"
                gaps.append(f"zip_bomb_ratio:{idx}")
            elif decoded["unsafe"]:
                entry["status"] = "unsafe"
                gaps.append(f"unsafe_member:{idx}")
            elif decoded["canonical"] in seen:
                if duplicate_policy == "reject":
                    entry["status"] = "duplicate_rejected"
                    gaps.append(f"duplicate_member:{decoded['name']}")
                else:
                    entry["status"] = "duplicate_skipped"
                    entry["duplicate_of"] = seen[decoded["canonical"]]
                    gaps.append(f"duplicate_skipped:{decoded['name']}")
            else:
                entry["status"] = "accepted"
                seen[decoded["canonical"]] = idx
            if decoded["non_ascii"] and decoded["encoding_guessed"]:
                gaps.append(f"non_ascii_encoding_guessed:{idx}:{decoded['encoding']}")
            entries.append(entry)
    if total_uncompressed > max_total_uncompressed_bytes:
        gaps.append(f"zip_uncompressed_limit_exceeded:{total_uncompressed}>{max_total_uncompressed_bytes}")
    reject_prefixes = (
        "duplicate_member:",
        "unsafe_member:",
        "unsafe_member_mode:",
        "zip_bomb_ratio:",
        "zip_entry_limit_exceeded:",
        "zip_uncompressed_limit_exceeded:",
    )
    state = "rejected" if any(g.startswith(reject_prefixes) for g in gaps) else "ok"
    return dict(state=state, entries=entries, gaps=gaps)
