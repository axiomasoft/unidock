"""Offline repository hygiene, backlog structure, manifest integrity, and doc link checks."""

import hashlib
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote

from tests.component_status import check_component_status
from tests.exception_budget import check_exception_budget

ROOT = Path(__file__).resolve().parents[1]
BACKLOG = ROOT / "backlog"
DOCS = ROOT / "docs"
BASELINE = ROOT / "benchmarks/baseline"
SCHEMA_DIR = ROOT / "schemas"
MIGRATIONS = ROOT / "migrations/pg19"

CORE_SCHEMAS = (
    "schemas/reader/v1/selection.json",
    "schemas/reader/v1/probe.json",
    "schemas/v1/event.json",
    "schemas/host/v1/host-ingest.json",
    "schemas/host/v1/host-response.json",
    "schemas/host/v1/host-read.json",
    *(
        f"schemas/v1/{name}.json"
        for name in [
            "ack",
            "address",
            "answer",
            "block",
            "candidate",
            "cell",
            "envelope",
            "gap",
            "inventory",
            "receipt",
            "response",
            "task",
            "transform",
        ]
    ),
)

# Shrink-only audited ceiling for production `unsafe` blocks/items in crates/*/src and bins/*/src.
RUST_UNSAFE_BUDGET: dict[str, int] = {
    "bins/pdf-render-worker": 11,
    "bins/reader-worker": 20,
    "bins/unidock": 6,
    "crates/core": 10,
    "crates/io": 4,
    "crates/process": 3,
    "crates/readers": 3,
}
_RUST_UNSAFE_RE = re.compile(r"\bunsafe\s*(?:\{|fn\b|impl\b|trait\b|extern\b)")


def require(condition, detail):
    if not condition:
        raise SystemExit(f"Repo check failed: {detail}")


def slug(text):
    return "".join(c for c in text.lower() if c in "-_ " or unicodedata.category(c)[0] in "LMN").replace(" ", "-")


def verify_sha256sums(
    directory: Path,
    *,
    prefix_filter: str | None = None,
    required_entries: tuple[str, ...] = (),
) -> int:
    manifest = directory / "SHA256SUMS"
    require(manifest.is_file(), f"missing {manifest.relative_to(ROOT)}")
    lines = [ln for ln in manifest.read_text(encoding="utf-8").splitlines() if ln.strip()]
    require(lines, f"empty {manifest.relative_to(ROOT)}")
    seen: dict[str, str] = {}
    for line in lines:
        expected, name = line.split("  ", 1)
        if prefix_filter is not None:
            require(
                name.startswith(prefix_filter),
                f"{manifest.relative_to(ROOT)}: entry must start with {prefix_filter}: {name}",
            )
            target = ROOT / name
        else:
            target = directory / name
        require(target.is_file() and not target.is_symlink(), f"missing manifest file: {name}")
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        require(actual == expected, f"SHA mismatch in {manifest.relative_to(ROOT)}: {name}")
        seen[name] = expected
    for rel in required_entries:
        require(rel in seen, f"unlisted required entry in {manifest.relative_to(ROOT)}: {rel}")
    return len(lines)


def check_backlog():
    require(BACKLOG.is_dir(), "missing backlog/ directory")
    index = BACKLOG / "README.md"
    require(index.is_file(), "missing backlog/README.md")
    index_text = index.read_text(encoding="utf-8")
    dirs = sorted(p for p in BACKLOG.iterdir() if p.is_dir())
    require(dirs, "no task folders found in backlog/")
    for task_dir in dirs:
        require(
            re.fullmatch(r"[a-z0-9-]+", task_dir.name) and not task_dir.is_symlink(),
            f"invalid backlog folder name: {task_dir.name}",
        )
        readme = task_dir / "README.md"
        require(readme.is_file() and not readme.is_symlink(), f"missing {readme.relative_to(ROOT)}")
        body = readme.read_text(encoding="utf-8")
        require(
            body.startswith("# ") and re.search(r"^- \[[ x]\] ", body, re.M),
            f"missing heading or checklist in {readme.relative_to(ROOT)}",
        )
        require(
            f"({task_dir.name}/README.md)" in index_text,
            f"backlog task not indexed in backlog/README.md: {task_dir.name}",
        )
    print(f"backlog: {len(dirs)} tasks")


def check_apps():
    client_dir = ROOT / "apps/client"
    if not client_dir.is_dir():
        return
    cargo_toml = client_dir / "Cargo.toml"
    require(cargo_toml.is_file() and not cargo_toml.is_symlink(), "missing apps/client/Cargo.toml")
    cargo_lock = client_dir / "Cargo.lock"
    require(cargo_lock.is_file() and not cargo_lock.is_symlink(), "missing apps/client/Cargo.lock")
    client_manifest = cargo_toml.read_text(encoding="utf-8")
    require("[workspace]" in client_manifest, "apps/client/Cargo.toml must declare its own [workspace]")
    for banned_dep in ("sqlx", "postgres", "tokio-postgres", "unidock-pg"):
        require(
            not re.search(rf"^\s*{re.escape(banned_dep)}\s*=", client_manifest, re.M),
            f"forbidden DB dependency {banned_dep} in apps/client/Cargo.toml",
        )
    root_manifest = (ROOT / "Cargo.toml").read_text(encoding="utf-8")
    require("apps/" not in root_manifest, "root Cargo.toml must not include apps/")
    src_dir = client_dir / "src"
    if src_dir.is_dir():
        for rs in sorted(src_dir.rglob("*.rs")):
            text = rs.read_text(encoding="utf-8")
            lines = len(text.splitlines())
            require(lines <= 500, f"{rs.relative_to(ROOT)} has {lines} lines (>500)")
            prod = text.split("#[cfg(test)]", 1)[0]
            for leak in ("estimates_domain", "tz_domain", "procurement_reconcile", "extensions/"):
                require(leak not in prod, f"domain leak {leak!r} in {rs.relative_to(ROOT)}")


def check_rust_ratchets():
    checked_files = 0
    total_unsafe = 0
    seen_pkgs: set[str] = set()
    for base_name in ("crates", "bins"):
        base = ROOT / base_name
        if not base.is_dir():
            continue
        for pkg in sorted(p for p in base.iterdir() if p.is_dir() and not p.is_symlink()):
            src_dir = pkg / "src"
            if not src_dir.is_dir():
                continue
            rel_pkg = f"{base_name}/{pkg.name}"
            seen_pkgs.add(rel_pkg)
            pkg_unsafe = 0
            for rs in sorted(src_dir.rglob("*.rs")):
                checked_files += 1
                text = rs.read_text(encoding="utf-8")
                lines = len(text.splitlines())
                require(lines <= 500, f"{rs.relative_to(ROOT)} has {lines} lines (>500)")
                prod = text.split("#[cfg(test)]", 1)[0]
                pkg_unsafe += len(_RUST_UNSAFE_RE.findall(prod))
            ceiling = RUST_UNSAFE_BUDGET.get(rel_pkg, 0)
            require(
                pkg_unsafe <= ceiling,
                f"unsafe budget exceeded in {rel_pkg}: {pkg_unsafe} > {ceiling} (audit required)",
            )
            total_unsafe += pkg_unsafe
    stale_keys = sorted(set(RUST_UNSAFE_BUDGET) - seen_pkgs)
    require(not stale_keys, f"stale RUST_UNSAFE_BUDGET entries: {stale_keys}")
    return checked_files, total_unsafe


def check_hygiene():
    for forbidden_dir in (
        "reports",
        "integrations",
        "engines/darkline",
        "research",
        "plan",
        "experiments",
        "examples",
    ):
        require(not (ROOT / forbidden_dir).exists(), f"forbidden directory exists: {forbidden_dir}")

    for pkg in ("adapters", "tools"):
        base = ROOT / pkg
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file() and p.suffix in (".json", ".sql", ".lock"):
                raise SystemExit(f"Repo check failed: non-code asset in Python package {p.relative_to(ROOT)}")

    for p in sorted((ROOT / "tests").rglob("*.py")):
        require(
            not re.search(r"test_stage\d+", p.name),
            f"stage-numbered test filename found: {p.relative_to(ROOT)}",
        )

    plan_code_re = re.compile(r"(^|_)(stage\d+|e\d{2}|g\d{2}|d\d{2})(_|\.|$)", re.I)
    for rel_dir in ("tests", "tools", "adapters", "ops", "bins/unidock/tests"):
        base = ROOT / rel_dir
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file() and p.suffix in (".py", ".rs"):
                require(
                    not plan_code_re.search(p.name),
                    f"opaque plan-coded filename found: {p.relative_to(ROOT)}",
                )

    for p in sorted(DOCS.glob("*.md")):
        require(
            p.name in ("README.md", "index.md"),
            f"topic doc must live in a docs/ section directory: docs/{p.name}",
        )
    for p in sorted(DOCS.rglob("*.md")):
        if ".vitepress" in p.parts:
            continue
        require(not p.name.startswith("next-session-"), f"session handoff found in docs/: {p.relative_to(ROOT)}")
        require(not re.search(r"\d{2}\.md$", p.name), f"stage-numbered doc found in docs/: {p.relative_to(ROOT)}")

    require(
        not (ROOT / "DECISIONS.md").exists(),
        "forbidden centralized DECISIONS.md exists; document decisions in docs/",
    )

    require(
        not (ROOT / "schemas/v2").exists(),
        "legacy schemas/v2/ must not exist; use v1/",
    )

    n_base = verify_sha256sums(BASELINE)
    n_mig = verify_sha256sums(MIGRATIONS)
    n_sch = verify_sha256sums(SCHEMA_DIR, prefix_filter="schemas/", required_entries=CORE_SCHEMAS)
    snap_dir = ROOT / "corpus/snapshots"
    n_snaps = verify_sha256sums(snap_dir)
    require(n_snaps == 71, f"expected 71 corpus snapshots in corpus/snapshots/SHA256SUMS, got {n_snaps}")
    listed_snaps = {
        ln.split("  ", 1)[1] for ln in (snap_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines() if ln.strip()
    }
    actual_snaps = {p.relative_to(snap_dir).as_posix() for p in snap_dir.rglob("*.snapshot.json.gz")}
    require(
        actual_snaps == listed_snaps,
        f"corpus/snapshots/SHA256SUMS mismatch: {sorted(actual_snaps ^ listed_snaps)}",
    )
    engine_sums = 0
    engines_root = ROOT / "engines"
    if engines_root.is_dir():
        for eng_dir in sorted(p for p in engines_root.iterdir() if p.is_dir() and not p.is_symlink()):
            if (eng_dir / "SHA256SUMS").is_file():
                engine_sums += verify_sha256sums(eng_dir)
    listed_schemas = {
        ln.split("  ", 1)[1]
        for ln in (SCHEMA_DIR / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    }
    all_schemas = {p.relative_to(ROOT).as_posix() for p in SCHEMA_DIR.rglob("*.json")}
    require(
        all_schemas == listed_schemas,
        f"schemas/SHA256SUMS mismatch: {sorted(all_schemas ^ listed_schemas)}",
    )
    tools_example = ROOT / "deploy/tools.example.json"
    if tools_example.is_file():
        import json as _json

        import jsonschema as _js

        tc_schema = _json.loads((SCHEMA_DIR / "providers/v1/tools-config.json").read_text(encoding="utf-8"))
        tc_data = _json.loads(tools_example.read_text(encoding="utf-8"))
        _js.Draft202012Validator(tc_schema).validate(tc_data)
        require(tc_data.get("agent_grant") is False, "deploy/tools.example.json agent_grant must be false")
        for gname, gval in (tc_data.get("gates") or {}).items():
            require(gval is False, f"deploy/tools.example.json gate {gname} must be false")
        for tname, tcfg in (tc_data.get("tools") or {}).items():
            require(tcfg.get("enabled") is False, f"deploy/tools.example.json tool {tname} must be disabled")
        for apid, apcfg in (tc_data.get("agents") or {}).items():
            require(apcfg.get("enabled") is False, f"deploy/tools.example.json agent {apid} must be disabled")
    check_apps()
    check_component_status(ROOT)
    check_exception_budget(ROOT)
    rs_files, rs_unsafe = check_rust_ratchets()
    print(
        f"hygiene: OK, baseline: {n_base}, migrations: {n_mig}, schemas: {n_sch} (core: {len(CORE_SCHEMAS)}), "
        f"snapshots: {n_snaps}, engine_sums: {engine_sums}, rust_src: {rs_files} (unsafe: {rs_unsafe})"
    )


def check_links():
    doc_pages = sorted(p for p in DOCS.rglob("*.md") if ".vitepress" not in p.parts)
    backlog_pages = sorted(BACKLOG.rglob("*.md"))
    ext_readmes = sorted((ROOT / "extensions").glob("*/README.md"))
    eng_readmes = sorted((ROOT / "engines").glob("*/README.md"))
    skill_pages = sorted((ROOT / ".agents/skills").rglob("*.md")) if (ROOT / ".agents/skills").is_dir() else []
    app_pages = [ROOT / "apps/client/README.md"] if (ROOT / "apps/client/README.md").is_file() else []
    pages = [
        ROOT / "README.md",
        ROOT / "AGENTS.md",
        *skill_pages,
        *app_pages,
        *doc_pages,
        *backlog_pages,
        BASELINE / "README.md",
        ROOT / "corpus/snapshots/README.md",
        ROOT / "engines/README.md",
        *eng_readmes,
        *ext_readmes,
    ]
    count = 0
    errors = []
    for p in pages:
        require(p.is_file(), f"missing doc page: {p}")
        doc = p.read_text(encoding="utf-8")
        require(len(re.findall(r"^```", doc, re.M)) % 2 == 0, f"unbalanced code fence in {p}")
        for line in doc.splitlines():
            for href in re.findall(r"\[[^\]]+\]\(([^)]+)\)", line):
                if "://" in href or href.startswith("mailto:"):
                    continue
                path, _, frag = unquote(href).partition("#")
                dst = (p.parent / path).resolve() if path else p
                count += 1
                if not dst.exists():
                    errors.append((str(p.relative_to(ROOT)), href, "missing"))
                elif frag and dst.is_file():
                    body = dst.read_text(encoding="utf-8")
                    heads = [slug(h) for h in re.findall(r"^#+ (.+)$", body, re.M)]
                    if re.fullmatch(r"L[0-9]+(-L[0-9]+)?", frag):
                        parts = frag.split("-")
                        start = int(parts[0][1:])
                        end = int(parts[-1][1:])
                        if not (1 <= start <= end <= len(body.splitlines())):
                            errors.append((str(p.relative_to(ROOT)), href, "line"))
                    elif frag not in heads:
                        errors.append((str(p.relative_to(ROOT)), href, "fragment"))
    print(f"markdown: {len(pages)}, local links: {count}, errors: {errors}")
    require(not errors, f"broken local links: {errors}")


if __name__ == "__main__":
    check_backlog()
    check_hygiene()
    check_links()
