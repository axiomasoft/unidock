"""Cross-check the documented inventory and release facts against repository files."""

import gzip
import json
import re
import tomllib
from pathlib import Path

REGISTRY = "docs/reference/component-status.md"
# Static application DDL follows the same unquoted identifier convention as pg19 CI.
# A partition is covered by its parent, and TEMP tables are per-session.
_TABLE = re.compile(
    r"^\s*CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?P<name>[a-z_]\w*(?:\.[a-z_]\w*)?)(?![\w.]|\s+PARTITION\s+OF\b)",
    re.I | re.M,
)
_ROW = re.compile(r"\| `([\w.-]+)` \| (действует|заготовка|устарело) \| \[([^\]]+)\]\(([^)]+)\) \|")
_SNAPSHOT_PAGES = ("README.md", "docs/README.md", "docs/reference/readiness.md")


def tables(root: Path) -> set[str]:
    names = set()
    for folder, default in (("pg19", "fs"), ("install", "install"), ("consumer", "sink")):
        for path in (root / "migrations" / folder).glob("*.sql"):
            for name in _TABLE.findall(path.read_text(encoding="utf-8")):
                names.add(name if "." in name else f"{default}.{name}")
    return names


def packages(root: Path) -> dict[str, str]:
    """Mark library packages linked by the service or either worker via Cargo dependencies."""
    dependencies: dict[str, set[str]] = {}
    pending = []
    for group in ("apps", "crates", "bins"):
        for path in (root / group).glob("*/Cargo.toml"):
            manifest = tomllib.loads(path.read_text(encoding="utf-8"))
            name = manifest["package"]["name"]
            dependencies[name] = {
                entry.get("package", key) if isinstance(entry, dict) else key
                for key, entry in manifest.get("dependencies", {}).items()
            }
            if group != "crates":
                pending.append(name)
    active = set()
    while pending:
        name = pending.pop()
        if name not in active:
            active.add(name)
            pending.extend((dependencies[name] & dependencies.keys()) - active)
    return {name: "действует" if name in active else "заготовка" for name in dependencies}


def registry_errors(root: Path, text: str) -> list[str]:
    expected_crates = packages(root)
    expected = tables(root) | expected_crates.keys()
    seen = set()
    errors = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.startswith("| `"):
            continue
        row = _ROW.fullmatch(line)
        if not row:
            errors.append(f"{REGISTRY}:{line_no}: expected component, status and consumer link")
            continue
        name, status, label, href = row.groups()
        if name in seen:
            errors.append(f"duplicate component: {name}")
        seen.add(name)
        if name in expected_crates and status != expected_crates[name]:
            errors.append(f"{name}: check Cargo dependencies and status")
        source = ((root / REGISTRY).parent / href).resolve()
        if not label.strip() or not source.is_relative_to(root) or not source.is_file():
            errors.append(f"{name}: invalid consumer: {href}")
            continue
        symbol = name.split(".")[-1]
        if not re.search(rf"(?<![\w-]){re.escape(symbol)}(?![\w-])", source.read_text(encoding="utf-8")):
            errors.append(f"{name}: no reference in {href}")
    if expected != seen:
        errors.append(f"component inventory mismatch: {sorted(expected ^ seen)}")
    return errors


def snapshot_facts(root: Path) -> set[tuple[str, str]]:
    result = set()
    for path in (root / "corpus/snapshots").rglob("*.snapshot.json.gz"):
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            data = json.load(stream)
        result.add((data["status"], data["cohort"]))
    return result


def documentation_errors(root: Path) -> list[str]:
    """Totals come from manifests. The snapshot label records history, not training eligibility."""
    rust = tomllib.loads((root / "rust-toolchain.toml").read_text(encoding="utf-8"))["toolchain"]["channel"]
    snapshots = snapshot_facts(root)
    errors = []
    for page in [root / "README.md", root / "AGENTS.md", *(root / "docs").rglob("*.md")]:
        if ".vitepress" in page.parts:
            continue
        rel = page.relative_to(root).as_posix()
        doc = page.read_text(encoding="utf-8")
        if any(version != rust for version in re.findall(r"Rust (\d+\.\d+\.\d+)", doc)):
            errors.append(f"{rel}: use Rust from rust-toolchain.toml ({rust})")
        if re.search(r"\b001\.\.\d{3}\b", doc):
            errors.append(f"{rel}: link migrations/pg19/SHA256SUMS instead of a fixed range")
        if re.search(
            r"\b\d+ (?:поставляемые JSON Schema|(?:базовых )?схем[ыа]?\b)|схем \(всего \d+\)",
            doc.replace("**", ""),
        ):
            errors.append(f"{rel}: use schemas/SHA256SUMS instead of a fixed count")
        if rel in _SNAPSHOT_PAGES:
            labels = set(re.findall(r"`status=([a-z_]+)`[^\n]*?`cohort=([a-z_]+)`", doc))
            if labels != snapshots:
                errors.append(f"{rel}: snapshot status/cohort mismatch, expected {sorted(snapshots)}")
    return errors


def check_component_status(root: Path) -> None:
    registry = (root / REGISTRY).read_text(encoding="utf-8")
    errors = registry_errors(root, registry) + documentation_errors(root)
    if errors:
        raise SystemExit("Repo check failed: " + "\n".join(errors))
