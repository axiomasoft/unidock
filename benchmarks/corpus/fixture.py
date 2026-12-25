"""Expose only the pinned demo workbook to the sender (resolved by digest, not doc ID)."""
import os
from pathlib import Path
import sys

from benchmarks.corpus import check, prepare, sha

FIXTURE_SIZE = 7051
FIXTURE_SHA = "8601f359eee37c8749abb9d19e8aabe9fcf7de23306dfa4ceb5bcf6cd16134f6"


def load_fixture_bytes(source: Path | None = None) -> bytes:
    """Resolve pinned demo workbook bytes from explicit path, FS_FIXTURE, or common corpus digest scan."""
    candidate = source or (Path(os.environ["FS_FIXTURE"]) if os.environ.get("FS_FIXTURE") else None)
    if candidate is not None:
        data = candidate.read_bytes()
        check(len(data) == FIXTURE_SIZE and sha(data) == FIXTURE_SHA, "book SHA")
        return data
    common = prepare() / "common"
    for path in sorted(common.glob("*.xlsx")):
        if path.stat().st_size != FIXTURE_SIZE:
            continue
        data = path.read_bytes()
        if sha(data) == FIXTURE_SHA:
            return data
    raise FileNotFoundError(f"pinned demo fixture (size={FIXTURE_SIZE}, sha={FIXTURE_SHA[:12]}...) not found")


def fixture(target):
    data = load_fixture_bytes()
    with (target / "book.xlsx").open("xb") as file:
        file.write(data)
        os.fchmod(file.fileno(), 0o444)


if __name__ == "__main__":
    fixture(Path(sys.argv[1]))
