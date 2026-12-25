"""Offline repository hygiene, active plan, baseline integrity, and doc link checks."""
import hashlib
import re
import unicodedata
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
PLAN = ROOT / "plan"
DOCS = ROOT / "docs"
BASELINE = ROOT / "benchmarks/baseline"


def require(condition, detail):
    if not condition:
        raise SystemExit(f"Repo check failed: {detail}")


def slug(text):
    return "".join(
        c for c in text.lower() if c in "-_ " or unicodedata.category(c)[0] in "LMN"
    ).replace(" ", "-")


def check_steps():
    labels = {"done": "✅ Готово", "current": "▶ Сейчас", "todo": "☐ Далее"}
    entries = sorted(
        p for p in PLAN.glob("*.md")
        if p.name not in ("README.md", "research-backlog.md")
    )
    require(entries, "no active stage files found in plan/")
    readme = (PLAN / "README.md").read_text()
    table = re.findall(r"^\| ([^|]+) \| \[(\d+) · [^]]+\]\(([^)]+)\)", readme, re.M)
    require(
        len(table) == len(entries),
        f"plan/README.md table count ({len(table)}) != stage files ({len(entries)})",
    )
    current = None
    expected_num = None
    for p, (label, num, link) in zip(entries, table):
        m = re.fullmatch(r"(\d{2})-(done|current|todo)-[a-z0-9-]+\.md", p.name)
        require(m and not p.is_symlink(), f"invalid stage filename: {p}")
        stage_no = int(m[1])
        if expected_num is None:
            expected_num = stage_no
        require(
            stage_no == expected_num and m[1] == num and link == p.name,
            f"stage mismatch or gap: {p.name} (expected {expected_num:02}, table {num}/{link})",
        )
        expected_num += 1
        require(label == labels[m[2]], f"wrong status label for {p.name}: {label}")
        body = p.read_text()
        require(
            body.startswith(f"# {num} · ") and re.search(r"^- \[[x ]\] ", body, re.M),
            f"missing heading or checklist in {p.name}",
        )
        if m[2] == "done":
            require(
                not current and not re.search(r"^- \[ \] ", body, re.M),
                f"unfinished checkbox in done stage {p.name}",
            )
        elif m[2] == "current":
            require(not current, f"multiple current stages: {current}, {p.name}")
            current = p.name
        else:
            require(current, f"todo stage {p.name} appears before current stage")
    print(f"steps: {len(entries)} ({entries[0].name[:2]}..{entries[-1].name[:2]}), current: {current or 'all done'}")


def check_hygiene():
    require(not (ROOT / "reports").exists(), "root reports/ must not exist; use target/reports/ and benchmarks/baseline/")
    require(not (ROOT / "integrations").exists(), "host-specific integrations/ must not exist in fasynthes")
    require(not (ROOT / "engines/darkline").exists(), "legacy engines/darkline/ crutch must not exist")
    require(not (ROOT / "research").exists(), "raw research/ archive should not live in working tree; see git 8b10856")
    for p in sorted(DOCS.glob("*.md")):
        require(not p.name.startswith("next-session-"), f"session handoff found in docs/: {p.name}")
        require(not re.search(r"\d{2}\.md$", p.name), f"stage-numbered doc found in docs/: {p.name}")
    manifest = BASELINE / "SHA256SUMS"
    require(manifest.is_file(), "missing benchmarks/baseline/SHA256SUMS")
    lines = [ln for ln in manifest.read_text().splitlines() if ln.strip()]
    require(lines, "empty benchmarks/baseline/SHA256SUMS")
    for line in lines:
        expected, name = line.split("  ", 1)
        target = BASELINE / name
        require(target.is_file() and not target.is_symlink(), f"missing baseline file: {name}")
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        require(actual == expected, f"baseline SHA mismatch: {name}")
    print(f"hygiene: OK, baseline files: {len(lines)}")


def check_links():
    doc_pages = sorted(
        p for p in DOCS.rglob("*.md")
        if ".vitepress" not in p.parts
    )
    pages = [
        ROOT / "README.md",
        ROOT / "DECISIONS.md",
        ROOT / "AGENTS.md",
        *doc_pages,
        *sorted(PLAN.glob("*.md")),
        *sorted((PLAN / "sessions").glob("*.md")),
        PLAN / "archive/README.md",
        BASELINE / "README.md",
        ROOT / "engines/README.md",
    ]
    count = 0
    errors = []
    for p in pages:
        require(p.is_file(), f"missing doc page: {p}")
        doc = p.read_text()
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
                    body = dst.read_text()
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
    check_steps()
    check_hygiene()
    check_links()
