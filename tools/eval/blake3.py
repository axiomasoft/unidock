"""Pure-Python BLAKE3 (256-bit default hash mode, per official specification)."""

from __future__ import annotations

import struct

_IV = (
    0x6A09E667,
    0xBB67AE85,
    0x3C6EF372,
    0xA54FF53A,
    0x510E527F,
    0x9B05688C,
    0x1F83D9AB,
    0x5BE0CD19,
)

_MSG_PERM = (2, 6, 3, 10, 7, 0, 4, 13, 1, 11, 12, 5, 9, 14, 15, 8)

_CHUNK_START = 1 << 0
_CHUNK_END = 1 << 1
_PARENT = 1 << 2
_ROOT = 1 << 3

_BLOCK_LEN = 64
_CHUNK_LEN = 1024
_MASK32 = 0xFFFFFFFF


def _rotr32(x: int, n: int) -> int:
    return ((x >> n) | (x << (32 - n))) & _MASK32


def _g(state: list[int], a: int, b: int, c: int, d: int, mx: int, my: int) -> None:
    state[a] = (state[a] + state[b] + mx) & _MASK32
    state[d] = _rotr32(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotr32(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b] + my) & _MASK32
    state[d] = _rotr32(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotr32(state[b] ^ state[c], 7)


def _round(state: list[int], m: list[int]) -> None:
    _g(state, 0, 4, 8, 12, m[0], m[1])
    _g(state, 1, 5, 9, 13, m[2], m[3])
    _g(state, 2, 6, 10, 14, m[4], m[5])
    _g(state, 3, 7, 11, 15, m[6], m[7])
    _g(state, 0, 5, 10, 15, m[8], m[9])
    _g(state, 1, 6, 11, 12, m[10], m[11])
    _g(state, 2, 7, 8, 13, m[12], m[13])
    _g(state, 3, 4, 9, 14, m[14], m[15])


def _compress(
    cv: tuple[int, ...],
    block_words: list[int],
    counter: int,
    block_len: int,
    flags: int,
) -> list[int]:
    state = [
        cv[0],
        cv[1],
        cv[2],
        cv[3],
        cv[4],
        cv[5],
        cv[6],
        cv[7],
        _IV[0],
        _IV[1],
        _IV[2],
        _IV[3],
        counter & _MASK32,
        (counter >> 32) & _MASK32,
        block_len,
        flags,
    ]
    m = list(block_words)
    for r in range(7):
        _round(state, m)
        if r < 6:
            m = [m[i] for i in _MSG_PERM]
    for i in range(8):
        state[i] ^= state[i + 8]
        state[i + 8] ^= cv[i]
    return state


def _words_from_bytes(data: bytes) -> list[int]:
    padded = data + b"\x00" * (_BLOCK_LEN - len(data))
    return list(struct.unpack("<16I", padded))


def _parent_output(
    left_cv: tuple[int, ...], right_cv: tuple[int, ...], flags: int
) -> tuple[tuple[int, ...], list[int], int, int, int]:
    block_words = list(left_cv) + list(right_cv)
    return (_IV, block_words, 0, _BLOCK_LEN, _PARENT | flags)


def _chunk_output(
    chunk: bytes, chunk_counter: int
) -> tuple[tuple[int, ...], list[int], int, int, int]:
    cv: tuple[int, ...] = _IV
    blocks_compressed = 0
    if not chunk:
        return (cv, _words_from_bytes(b""), chunk_counter, 0, _CHUNK_START | _CHUNK_END)
    offset = 0
    while offset < len(chunk):
        block = chunk[offset : offset + _BLOCK_LEN]
        is_last = offset + _BLOCK_LEN >= len(chunk)
        flags = (_CHUNK_START if blocks_compressed == 0 else 0) | (_CHUNK_END if is_last else 0)
        words = _words_from_bytes(block)
        if is_last:
            return (cv, words, chunk_counter, len(block), flags)
        cv = tuple(_compress(cv, words, chunk_counter, len(block), flags)[:8])
        blocks_compressed += 1
        offset += _BLOCK_LEN
    raise AssertionError("unreachable")


def blake3_hex(data: bytes) -> str:
    """Compute the standard 256-bit BLAKE3 hex digest for arbitrary bytes."""
    cv_stack: list[tuple[int, ...]] = []
    chunk_counter = 0

    def push_cv(new_cv: tuple[int, ...], total_chunks: int) -> None:
        nonlocal cv_stack
        cur = new_cv
        tc = total_chunks
        while (tc & 1) == 0:
            left = cv_stack.pop()
            out_cv, out_w, out_c, out_l, out_f = _parent_output(left, cur, 0)
            cur = tuple(_compress(out_cv, out_w, out_c, out_l, out_f)[:8])
            tc >>= 1
        cv_stack.append(cur)

    if len(data) <= _CHUNK_LEN:
        out_cv, out_w, out_c, out_l, out_f = _chunk_output(data, 0)
        digest_words = _compress(out_cv, out_w, out_c, out_l, out_f | _ROOT)[:8]
        return struct.pack("<8I", *digest_words).hex()

    offset = 0
    while offset + _CHUNK_LEN < len(data):
        chunk = data[offset : offset + _CHUNK_LEN]
        out_cv, out_w, out_c, out_l, out_f = _chunk_output(chunk, chunk_counter)
        chunk_cv = tuple(_compress(out_cv, out_w, out_c, out_l, out_f)[:8])
        chunk_counter += 1
        push_cv(chunk_cv, chunk_counter)
        offset += _CHUNK_LEN

    last_chunk = data[offset:]
    out_cv, out_w, out_c, out_l, out_f = _chunk_output(last_chunk, chunk_counter)
    while cv_stack:
        cur_cv = tuple(_compress(out_cv, out_w, out_c, out_l, out_f)[:8])
        left = cv_stack.pop()
        out_cv, out_w, out_c, out_l, out_f = _parent_output(left, cur_cv, 0)

    digest_words = _compress(out_cv, out_w, out_c, out_l, out_f | _ROOT)[:8]
    return struct.pack("<8I", *digest_words).hex()


# Official BLAKE3 test vectors (first 32 bytes of extended output)
BLAKE3_OFFICIAL_VECTORS: dict[str, tuple[bytes, str]] = {
    "empty": (
        b"",
        "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262",
    ),
    "len_1": (
        bytes(i % 251 for i in range(1)),
        "2d3adedff11b61f14c886e35afa036736dcd87a74d27b5c1510225d0f592e213",
    ),
    "len_64": (
        bytes(i % 251 for i in range(64)),
        "4eed7141ea4a5cd4b788606bd23f46e212af9cacebacdc7d1f4c6dc7f2511b98",
    ),
    "len_1024": (
        bytes(i % 251 for i in range(1024)),
        "42214739f095a406f3fc83deb889744ac00df831c10daa55189b5d121c855af7",
    ),
    "len_1025": (
        bytes(i % 251 for i in range(1025)),
        "d00278ae47eb27b34faecf67b4fe263f82d5412916c1ffd97c8cb7fb814b8444",
    ),
    "len_2048": (
        bytes(i % 251 for i in range(2048)),
        "e776b6028c7cd22a4d0ba182a8bf62205d2ef576467e838ed6f2529b85fba24a",
    ),
}


def verify_blake3_vectors() -> tuple[bool, list[str]]:
    errors: list[str] = []
    for name, (payload, expected) in BLAKE3_OFFICIAL_VECTORS.items():
        actual = blake3_hex(payload)
        if actual != expected:
            errors.append(f"{name}: expected {expected}, got {actual}")
    return len(errors) == 0, errors
