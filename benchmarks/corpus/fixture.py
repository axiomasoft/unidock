"""Expose only the pinned demo workbook to the sender."""
import os
from pathlib import Path
import sys

from benchmarks.corpus import check, prepare, sha


def fixture(target):
    data = (prepare() / "common/MIX-XLSX-001.xlsx").read_bytes()
    check(len(data) == 7051 and sha(data) ==
          "8601f359eee37c8749abb9d19e8aabe9fcf7de23306dfa4ceb5bcf6cd16134f6", "book SHA")
    with (target / "book.xlsx").open("xb") as file:
        file.write(data)
        os.fchmod(file.fileno(), 0o444)


if __name__ == "__main__":
    fixture(Path(sys.argv[1]))
