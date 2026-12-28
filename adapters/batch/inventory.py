"""Take a deterministic inventory without following directory or file links."""

import hashlib
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from adapters.batch.archives import detect_multivolume

LIMIT = 12 << 20
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY


@contextmanager
def opened(name, flags, parent=None):
    fd = os.open(name, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def entries(fd, prefix=()):
    for name in sorted(os.listdir(fd), key=os.fsencode):
        path = prefix + (name,)
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                if len(path) >= 128:
                    yield path, "directory_depth"
                    continue
                with opened(name, DIRECTORY, fd) as child:
                    if not os.path.samestat(info, os.fstat(child)):
                        raise OSError("changed")
                    yield from entries(child, path)
            elif stat.S_ISREG(info.st_mode):
                yield path, None
            else:
                yield path, "symlink" if stat.S_ISLNK(info.st_mode) else "special_file"
        except OSError:
            yield path, "inaccessible"


def content(fd, path):
    name, *rest = path
    if name in ("", ".", "..") or "/" in name:
        raise ValueError("unsafe path")
    if rest:
        with opened(name, DIRECTORY, fd) as child:
            return content(child, rest)
    with opened(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, fd) as source:
        info = os.fstat(source)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("special file")
        digest = hashlib.sha256()
        body = bytearray()
        size = 0
        while chunk := os.read(source, 131072):
            size += len(chunk)
            if size > info.st_size:
                raise OSError("changed")
            digest.update(chunk)
            if len(body) < LIMIT:
                body.extend(chunk[: LIMIT - len(body)])
        if size != info.st_size or info.st_ctime_ns != os.fstat(source).st_ctime_ns:
            raise OSError("changed")
        return size, digest.hexdigest(), body


def signature(raw):
    for magic, fmt in [
        (b"%PDF-", "pdf"),
        (b"\xff\xd8\xff", "jpg"),
        (b"PK\x07\x08", "zip_split"),
        (b"PK\x03\x04", "zip"),
        (b"\xd0\xcf\x11\xe0", "ole"),
        (b"{\\rtf", "rtf"),
        (b"\x89PNG", "png"),
        (b"Rar!\x1a\x07", "rar"),
        (b"7z\xbc\xaf\x27\x1c", "7z"),
    ]:
        if raw.startswith(magic):
            return fmt
    return None


def inventory(fd, root, corpus=None):
    inputs = entries(fd) if corpus is None else ((Path(p).parts, None) for p in corpus)
    seen: dict[str, str] = {}
    for path, error in inputs:
        name = "/".join(path)
        size = sha = fmt = None
        mv = None
        if not error:
            try:
                size, sha, raw = content(fd, path)
                fmt = signature(raw)
                info = detect_multivolume(name, bytes(raw[:64]))
                if info.is_multivolume:
                    mv = info.to_dict()
            except OSError:
                error = "inaccessible_or_changed"
        if corpus is not None:
            ref = corpus[name]
            if (size, sha) != (ref["bytes"], ref["sha"]):
                raise ValueError("corpus mismatch")
        namespace = b"corpus" if corpus is not None else os.fsencode(root)
        key = hashlib.sha256(
            b"batch/1\0" + namespace + b"\0" + os.fsencode(name) + b"\0" + (sha or "").encode()
        ).hexdigest()
        row = dict(
            protocol="batch/1",
            id=key,
            path=name,
            bytes=size,
            sha=sha,
            signature=fmt,
            duplicate_of=seen.get(sha) if sha else None,
            inventory_error=error,
        )
        if mv is not None:
            row["multivolume"] = mv
        if corpus is not None:
            row.update(code=ref["code"], group=ref["group"], declared=ref["format"])
        if sha:
            seen.setdefault(sha, key)
        yield row
