"""Contract tests for GitHub Actions workflows, permissions, SHA pinning, and suite gates."""
from pathlib import Path
import re
import unittest

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SHA_REF_RE = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


def _load(path: Path) -> dict:
    # BaseLoader keeps keys such as "on" and values such as "false" literal.
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _iter_steps(steps_list: list, actions: dict):
    for step in steps_list:
        yield step
        ref = step.get("uses", "")
        if ref.startswith("./"):
            action_key = ref[2:].rstrip("/")
            yield from _iter_steps(actions[action_key]["runs"]["steps"], actions)


class WorkflowContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflows = {
            path.stem: _load(path)
            for path in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"))
        }
        cls.actions = {
            str(path.parent.relative_to(REPO_ROOT)): _load(path)
            for path in sorted((REPO_ROOT / ".github" / "actions").glob("*/action.yml"))
        }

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

    def test_permissions_timeouts_and_no_continue_on_error(self) -> None:
        for name, wf in self.workflows.items():
            self.assertEqual(wf.get("permissions"), {"contents": "read"}, f"{name}: top-level permissions")
            for job_id, job in wf["jobs"].items():
                self.assertGreater(int(job["timeout-minutes"]), 0, f"{name}.{job_id}: timeout-minutes")
                job_perms = job.get("permissions", {})
                self.assertFalse(
                    set(job_perms.values()) - {"read"},
                    f"{name}.{job_id}: write permission not allowed ({job_perms})",
                )
                self.assertNotIn("continue-on-error", job, f"{name}.{job_id}: continue-on-error")
                for step in _iter_steps(job.get("steps", []), self.actions):
                    self.assertNotIn("continue-on-error", step, f"{name}.{job_id}: step continue-on-error")

    def test_actions_are_sha_pinned_and_safe(self) -> None:
        all_step_lists = []
        for name, wf in self.workflows.items():
            for job_id, job in wf["jobs"].items():
                all_step_lists.append((f"{name}.{job_id}", job.get("steps", [])))
        for action_name, action in self.actions.items():
            all_step_lists.append((action_name, action["runs"]["steps"]))

        for owner, step_list in all_step_lists:
            for step in step_list:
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
        self.assertIn("preflight", jobs)
        raw_needs = jobs["ci-ok"].get("needs", [])
        gated = {raw_needs} if isinstance(raw_needs, str) else set(raw_needs)
        expected = set(jobs.keys()) - {"ci-ok"}
        self.assertEqual(gated, expected)


if __name__ == "__main__":
    unittest.main()
