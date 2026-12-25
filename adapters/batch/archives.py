"""Multivolume archive detection and member-name/duplicate policies (stdlib only)."""
from collections import defaultdict
from dataclasses import dataclass
import io
from pathlib import Path
import re
import unicodedata
import zipfile

ZIP_SPLIT_MAGIC = b"PK\x07\x08"
RAR4_MAGIC = b"Rar!\x1a\x07\x00"
RAR5_MAGIC = b"Rar!\x1a\x07\x01\x00"
SEVENZ_MAGIC = b"7z\xbc\xaf\x27\x1c"

_PATTERNS = (
    ("zip_split", re.compile(r"^(?P<base>.+)\.z(?P<vol>\d{2,})$", re.I)),
    ("zip_split", re.compile(r"^(?P<base>.+\.zip)\.(?P<vol>\d{3,})$", re.I)),
    ("rar_part", re.compile(r"^(?P<base>.+)\.part(?P<vol>\d+)\.rar$", re.I)),
    ("rar_legacy", re.compile(r"^(?P<base>.+)\.r(?P<vol>\d{2,})$", re.I)),
    ("7z_split", re.compile(r"^(?P<base>.+\.7z)\.(?P<vol>\d{3,})$", re.I)),
    ("generic_split", re.compile(r"^(?P<base>.+)\.(?P<vol>\d{3,})$", re.I)),
)


@dataclass(frozen=True)
class MultivolumeInfo:
    is_multivolume: bool
    kind: str | None = None
    base_key: str | None = None
    volume_index: int | None = None

    def to_dict(self):
        return dict(
            is_multivolume=self.is_multivolume,
            kind=self.kind,
            base_key=self.base_key,
            volume_index=self.volume_index,
        )


def _read_vint(buf, offset):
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


def _rar5_is_volume(head):
    # RAR5 layout after 8-byte signature: 4-byte CRC32, vint header_size,
    # vint header_type (1 = MAIN), vint header_flags, optional vint extra_area_size,
    # vint archive_flags (0x0001 = VOLUME).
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


def detect_multivolume(path, head=b""):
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
        # MAIN_HEAD flags at offset 10 (little-endian u16); bit 0x0001 = MHD_VOLUME.
        flags = int.from_bytes(head[10:12], "little")
        if flags & 0x0001:
            return MultivolumeInfo(True, "rar4_volume_flag", str(p).casefold(), None)
    if head.startswith(RAR5_MAGIC) and len(head) >= 16:
        if _rar5_is_volume(head):
            return MultivolumeInfo(True, "rar5_volume_flag", str(p).casefold(), None)
    return MultivolumeInfo(False)


def group_multivolume_sets(paths):
    """Group multivolume archive paths by base key and report missing volume numbers."""
    grouped = defaultdict(list)
    for item in paths:
        info = detect_multivolume(item)
        if info.is_multivolume and info.base_key is not None:
            grouped[info.base_key].append((info.volume_index, info.kind, str(item)))
    result = {}
    for base_key, items in sorted(grouped.items()):
        indices = sorted({idx for idx, _, _ in items if idx is not None})
        if indices:
            start = 0 if indices[0] == 0 else 1
            expected = set(range(start, indices[-1] + 1))
            missing = sorted(expected - set(indices))
        else:
            missing = []
        result[base_key] = dict(
            base_key=base_key,
            kind=items[0][1],
            volumes=[name for _, _, name in sorted(items, key=lambda t: (t[0] or 0, t[2]))],
            indices=indices,
            missing_volumes=missing,
            complete=bool(indices) and not missing,
        )
    return result


def _cyrillic_score(text):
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


def decode_member_name(raw, flag_bits):
    """Decode ZIP member name safely with explicit UTF-8 flag or cp866/cp1251 heuristic."""
    if isinstance(raw, str):
        raw_bytes = raw.encode("utf-8")
    else:
        raw_bytes = bytes(raw)
    utf8_flag = bool(flag_bits & 0x0800)
    encoding_guessed = False
    if utf8_flag:
        name = raw_bytes.decode("utf-8")
        encoding = "UTF-8"
    elif raw_bytes.isascii():
        name = raw_bytes.decode("ascii")
        encoding = "ASCII"
    else:
        c866 = raw_bytes.decode("cp866", errors="replace")
        c1251 = raw_bytes.decode("cp1251", errors="replace")
        if _cyrillic_score(c866) >= _cyrillic_score(c1251):
            name, encoding = c866, "cp866"
        else:
            name, encoding = c1251, "cp1251"
        encoding_guessed = True
    parts = name.rstrip("/").split("/")
    unsafe = (
        not name
        or name.startswith("/")
        or "\\" in name
        or any(ord(c) < 32 or ord(c) == 127 for c in name)
        or any(part in (".", "..") for part in parts)
    )
    canonical = unicodedata.normalize("NFC", name).casefold()
    return dict(
        name=name,
        canonical=canonical,
        encoding=encoding,
        encoding_guessed=encoding_guessed,
        non_ascii=not raw_bytes.isascii(),
        raw_hex=raw_bytes.hex(),
        unsafe=unsafe,
    )


def audit_zip_members(raw_bytes, *, duplicate_policy="reject"):
    """Audit ZIP member names for duplicates, non-ASCII encodings and unsafe paths."""
    if duplicate_policy not in ("reject", "keep_first_with_gap"):
        raise ValueError(f"unsupported duplicate_policy: {duplicate_policy}")
    if raw_bytes.startswith(ZIP_SPLIT_MAGIC):
        return dict(state="multivolume", entries=[], gaps=["multivolume_archive"])
    gaps = []
    entries = []
    seen = {}
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        for idx, info in enumerate(zf.infolist()):
            raw_name = info.filename.encode("utf-8") if info.flag_bits & 0x0800 else info.filename.encode("cp437", errors="surrogateescape")
            decoded = decode_member_name(raw_name, info.flag_bits)
            entry = dict(index=idx, **decoded)
            if decoded["unsafe"]:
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
    state = "rejected" if any(g.startswith("duplicate_member:") or g.startswith("unsafe_member:") for g in gaps) else "ok"
    return dict(state=state, entries=entries, gaps=gaps)
