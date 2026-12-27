"""Cargo-compatible SemVer and VersionReq matching helpers for offline RustSec audits."""

from __future__ import annotations

from collections.abc import Callable

SemVer = tuple[int, int, int, tuple[int | str, ...]]

_ORDERED_OPS: tuple[str, ...] = (">=", "<=", "!=", "==", "=", ">", "<", "^", "~")
_CMP_OPS: dict[str, Callable[[int], bool]] = {
    ">=": lambda c: c >= 0,
    "<=": lambda c: c <= 0,
    ">": lambda c: c > 0,
    "<": lambda c: c < 0,
    "=": lambda c: c == 0,
    "==": lambda c: c == 0,
    "!=": lambda c: c != 0,
}


def parse_semver(ver: str) -> SemVer | None:
    """Parse a core semver version (ignoring +build metadata)."""
    core = ver.strip().lstrip("v").split("+", 1)[0]
    if not core:
        return None
    if "-" in core:
        num_part, pre_part = core.split("-", 1)
        pre: tuple[int | str, ...] = tuple(int(tok) if tok.isdigit() else tok for tok in pre_part.split("."))
    else:
        num_part = core
        pre = ()
    nums: list[int] = []
    for part in num_part.split("."):
        if not part.isdigit():
            return None
        nums.append(int(part))
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2], pre)


def cmp_semver(a: SemVer, b: SemVer) -> int:
    if a[:3] != b[:3]:
        return -1 if a[:3] < b[:3] else 1
    ap, bp = a[3], b[3]
    if not ap or not bp:
        return 0 if ap == bp else (1 if not ap else -1)
    for x, y in zip(ap, bp):
        if x == y:
            continue
        if isinstance(x, int) and isinstance(y, int):
            return -1 if x < y else 1
        if isinstance(x, int) != isinstance(y, int):
            return -1 if isinstance(x, int) else 1
        return -1 if str(x) < str(y) else 1
    return -1 if len(ap) < len(bp) else (1 if len(ap) > len(bp) else 0)


def _split_op(atom: str) -> tuple[str, str]:
    for op in _ORDERED_OPS:
        if atom.startswith(op):
            return op, atom[len(op) :].strip()
    return "^", atom


def _match_wildcard(v: SemVer, target_str: str) -> bool:
    parts = [p.strip() for p in target_str.split("-", 1)[0].split("+", 1)[0].split(".")]
    prefix: list[int] = []
    for part in parts:
        if part in ("*", "x", "X"):
            break
        if not part.isdigit():
            return False
        prefix.append(int(part))
    if not prefix:
        return True
    if len(prefix) == 1:
        lower: SemVer = (prefix[0], 0, 0, ())
        upper: SemVer = (prefix[0] + 1, 0, 0, ())
    else:
        lower = (prefix[0], prefix[1], 0, ())
        upper = (prefix[0], prefix[1] + 1, 0, ())
    return cmp_semver(v, lower) >= 0 and cmp_semver(v, upper) < 0


def _caret_upper(t: SemVer, raw_len: int) -> SemVer:
    maj, mn, pa, _ = t
    if maj > 0 or raw_len == 1:
        return (maj + 1, 0, 0, ())
    if mn > 0 or raw_len == 2:
        return (0, mn + 1, 0, ())
    return (0, 0, pa + 1, ())


def match_atom(ver_str: str, atom: str) -> bool:
    """Match a Cargo VersionReq atom including wildcards ('1.*', '0.4.*')."""
    atom = atom.strip()
    if not atom or atom in ("*", "x", "X"):
        return True
    v = parse_semver(ver_str)
    if v is None:
        return False
    op, target_str = _split_op(atom)
    raw_nums = target_str.split("-", 1)[0].split("+", 1)[0].split(".")
    if any(p in ("*", "x", "X") for p in raw_nums):
        return _match_wildcard(v, target_str)
    t = parse_semver(target_str)
    if t is None:
        return False
    cmp_val = cmp_semver(v, t)
    cmp_fn = _CMP_OPS.get(op)
    if cmp_fn is not None:
        return cmp_fn(cmp_val)
    if cmp_val < 0:
        return False
    if op == "^":
        return cmp_semver(v, _caret_upper(t, len(raw_nums))) < 0
    if op == "~":
        maj, mn, _, _ = t
        upper = (maj + 1, 0, 0, ()) if len(raw_nums) == 1 else (maj, mn + 1, 0, ())
        return cmp_semver(v, upper) < 0
    return False


def matches_any_req(ver_str: str, reqs: list[str]) -> bool:
    """Return True if ver_str satisfies at least one Cargo VersionReq string."""
    for req in reqs:
        atoms = [a.strip() for a in req.split(",") if a.strip()]
        if atoms and all(match_atom(ver_str, a) for a in atoms):
            return True
    return False


def is_version_vulnerable(ver_str: str, versions_meta: dict) -> bool:
    """Return True if ver_str is NOT covered by [versions].patched or [versions].unaffected."""
    patched = [str(r) for r in versions_meta.get("patched", ()) if r]
    unaffected = [str(r) for r in versions_meta.get("unaffected", ()) if r]
    if unaffected and matches_any_req(ver_str, unaffected):
        return False
    if patched and matches_any_req(ver_str, patched):
        return False
    return True
