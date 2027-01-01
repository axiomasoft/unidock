"""Contract tests for GitHub Actions workflows, permissions, SHA pinning, and suite gates."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SHA_REF_RE = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
TEMPLATE_INJECTION_RE = re.compile(r"\$\{\{\s*(?:inputs|github\.event|matrix)\.")
SOFT_BYPASS_RE = re.compile(r"UNIDOCK_[A-Z0-9_]*_ENFORCED")


def _load(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    # Ensure strict YAML validity as well as literal string preservation via BaseLoader.
    yaml.safe_load(raw)
    return yaml.load(raw, Loader=yaml.BaseLoader)  # noqa: S506  # BaseLoader cannot instantiate arbitrary objects


def _iter_steps(steps_list: list, actions: dict):
    for step in steps_list:
        yield step
        ref = step.get("uses", "")
        if ref.startswith("./"):
            action_key = ref[2:].rstrip("/")
            yield from _iter_steps(actions[action_key]["runs"]["steps"], actions)


class WorkflowContractTests(unittest.TestCase):
    def test_cli_integration_suites_reach_ci(self) -> None:
        # Only the migration drill, throughput and wire proxy need dedicated installations.
        dedicated = {"migration", "db_throughput", "pg_concurrency_elle"}
        cases = {path.stem for path in (REPO_ROOT / "bins/unidock/tests").glob("*.rs")}
        scripts = [
            REPO_ROOT / "tests/verify.sh",
            REPO_ROOT / ".github/workflows/ci-heavy.yml",
            REPO_ROOT / ".github/workflows/ci-rust.yml",
        ]
        verify = scripts[0].read_text(encoding="utf-8")
        for path in (REPO_ROOT / "tests/verify").glob("verify_*.sh"):
            if str(path.relative_to(REPO_ROOT)) in verify:
                scripts.append(path)
        runs = "\n".join(path.read_text(encoding="utf-8") for path in scripts)
        targets = set(re.findall(r"--test\s+([a-z0-9_]+)\b", runs))
        self.assertEqual(sorted(cases - targets - dedicated), [], "CLI test targets missing from CI")

    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow_paths = sorted((REPO_ROOT / ".github" / "workflows").glob("*.y*ml"))
        cls.action_paths = sorted((REPO_ROOT / ".github" / "actions").glob("*/action.y*ml"))
        cls.workflows = {path.stem: _load(path) for path in cls.workflow_paths}
        cls.actions = {str(path.parent.relative_to(REPO_ROOT)): _load(path) for path in cls.action_paths}

    def test_workflows_and_actions_parse_cleanly(self) -> None:
        for wf_name in ("ci", "ci-hygiene-python", "ci-rust", "ci-ops-security", "ci-heavy", "deep-checks"):
            self.assertIn(wf_name, self.workflows)
        for action_name in (
            ".github/actions/setup-unidock",
            ".github/actions/setup-rustsec-db",
            ".github/actions/install-pinned-bin",
            ".github/actions/check-clean",
        ):
            self.assertIn(action_name, self.actions)

    def test_no_update_bots_or_scheduled_nightly(self) -> None:
        for pattern in (".github/dependabot.y*ml", ".github/renovate.json*", "renovate.json*"):
            self.assertFalse(list(REPO_ROOT.glob(pattern)), f"forbidden bot config: {pattern}")
        self.assertFalse((REPO_ROOT / ".github" / "workflows" / "nightly.yml").exists())
        for name, wf in self.workflows.items():
            triggers = wf.get("on", {})
            self.assertNotIn("schedule", triggers, f"{name}: scheduled cron is forbidden")
            self.assertNotIn("pull_request_target", triggers, f"{name}: pull_request_target is forbidden")

    def test_deep_checks_is_manual_only(self) -> None:
        self.assertIn("deep-checks", self.workflows)
        triggers = self.workflows["deep-checks"]["on"]
        self.assertEqual(set(triggers.keys()), {"workflow_dispatch"})

    def test_no_soft_warning_enforced_bypasses_in_ci(self) -> None:
        for path in (*self.workflow_paths, *self.action_paths):
            text = path.read_text(encoding="utf-8")
            hits = SOFT_BYPASS_RE.findall(text)
            self.assertEqual(hits, [], f"soft-warning bypass variables forbidden in {path.name}: {hits}")

    def test_permissions_timeouts_and_no_continue_on_error(self) -> None:
        for name, wf in self.workflows.items():
            self.assertEqual(wf.get("permissions"), {"contents": "read"}, f"{name}: top-level permissions")
            for job_id, job in wf["jobs"].items():
                job_perms = job.get("permissions", {})
                self.assertFalse(
                    set(job_perms.values()) - {"read"},
                    f"{name}.{job_id}: write permission not allowed ({job_perms})",
                )
                self.assertNotIn("continue-on-error", job, f"{name}.{job_id}: continue-on-error")
                job_uses = job.get("uses")
                if job_uses and "steps" not in job:
                    self.assertTrue(
                        job_uses.startswith("./.github/workflows/"),
                        f"{name}.{job_id}: reusable workflow must be local or SHA-pinned: {job_uses}",
                    )
                    target_stem = Path(job_uses).stem
                    self.assertIn(target_stem, self.workflows, f"{name}.{job_id}: missing target {job_uses}")
                    continue
                self.assertGreater(int(job["timeout-minutes"]), 0, f"{name}.{job_id}: timeout-minutes")
                for step in _iter_steps(job.get("steps", []), self.actions):
                    self.assertNotIn("continue-on-error", step, f"{name}.{job_id}: step continue-on-error")

    def test_actions_are_sha_pinned_and_safe(self) -> None:
        all_step_lists = []
        for name, wf in self.workflows.items():
            for job_id, job in wf["jobs"].items():
                job_uses = job.get("uses")
                if job_uses and not job_uses.startswith("./"):
                    self.assertRegex(
                        job_uses, SHA_REF_RE, f"{name}.{job_id}: reusable workflow must be SHA-pinned: {job_uses}"
                    )
                all_step_lists.append((f"{name}.{job_id}", job.get("steps", [])))
        for action_name, action in self.actions.items():
            all_step_lists.append((action_name, action["runs"]["steps"]))

        for owner, step_list in all_step_lists:
            for step in step_list:
                run_body = step.get("run", "")
                if isinstance(run_body, str) and run_body:
                    self.assertIsNone(
                        TEMPLATE_INJECTION_RE.search(run_body),
                        f"{owner}: untrusted expression interpolated directly in run: {run_body[:120]}",
                    )
                ref = step.get("uses")
                if not ref or ref.startswith("./"):
                    continue
                self.assertRegex(ref, SHA_REF_RE, f"{owner}: action must be pinned to 40-char SHA: {ref}")
                if ref.startswith("actions/checkout@"):
                    self.assertEqual(
                        step.get("with", {}).get("persist-credentials"),
                        "false",
                        f"{owner}: checkout must set persist-credentials: false",
                    )
                if ref.startswith("actions/cache/"):
                    self.assertNotIn("secrets.", str(step), f"{owner}: cache must not reference secrets")
                if ref.startswith("actions/cache/save@"):
                    cond = step.get("if", "")
                    self.assertIn("github.event_name == 'push'", cond, f"{owner}: cache save guard")
                    self.assertIn("refs/heads/main", cond, f"{owner}: cache save main guard")

    def test_ci_ok_gates_every_other_ci_job(self) -> None:
        jobs = self.workflows["ci"]["jobs"]
        self.assertIn("ci-ok", jobs)
        raw_needs = jobs["ci-ok"].get("needs", [])
        gated = {raw_needs} if isinstance(raw_needs, str) else set(raw_needs)
        expected = set(jobs.keys()) - {"ci-ok"}
        self.assertEqual(gated, expected)

        effective_jobs = set()
        for job_id in gated:
            job = jobs[job_id]
            job_uses = job.get("uses", "")
            if job_uses.startswith("./.github/workflows/"):
                effective_jobs.update(self.workflows[Path(job_uses).stem]["jobs"].keys())
            else:
                effective_jobs.add(job_id)

        for required_job in (
            "preflight",
            "hygiene",
            "python-quality",
            "rust-lint",
            "rust-test",
            "rust-client",
            "shell-and-containers",
            "supply-chain",
            "verify-full",
            "docker-e2e",
        ):
            self.assertIn(required_job, effective_jobs, f"missing expected CI job: {required_job}")

    def test_heavy_does_not_depend_on_hygiene_python(self) -> None:
        jobs = self.workflows["ci"]["jobs"]
        heavy = jobs["heavy"]
        raw_needs = heavy.get("needs", [])
        heavy_needs = {raw_needs} if isinstance(raw_needs, str) else set(raw_needs)
        self.assertNotIn("hygiene-python", heavy_needs)
        self.assertNotIn("hygiene-python", heavy.get("if", ""))

        raw_ci_ok_needs = jobs["ci-ok"].get("needs", [])
        ci_ok_needs = {raw_ci_ok_needs} if isinstance(raw_ci_ok_needs, str) else set(raw_ci_ok_needs)
        self.assertIn("hygiene-python", ci_ok_needs)
        self.assertIn("heavy", ci_ok_needs)

    def test_supply_chain_audit_prints_report_on_failure(self) -> None:
        steps = self.workflows["ci-ops-security"]["jobs"]["supply-chain"]["steps"]
        audit_steps = [s for s in steps if "tools.security.audit" in s.get("run", "")]
        self.assertEqual(len(audit_steps), 1, "expected exactly one tools.security.audit step")
        run_body = audit_steps[0]["run"]
        self.assertIn("target/reports/supply-chain.json", run_body)
        self.assertIn("cat target/reports/supply-chain.json", run_body)
        self.assertNotRegex(run_body, r"tools\.security\.audit[^\n]*>\s*/dev/null\s*$")


if __name__ == "__main__":
    unittest.main()
