"""Security invariant tests for deploy/ Compose files, Dockerfiles, .dockerignore, and container scripts."""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"


def _load_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"expected mapping in {path}"
    return data


def _merge_service(base: dict, overlay: dict) -> dict:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            nested = dict(merged[key])
            nested.update(value)
            merged[key] = nested
        else:
            merged[key] = value
    return merged


def _effective_services(path: Path, base_services: dict[str, dict]) -> dict[str, dict]:
    raw = _load_yaml(path)
    services = raw.get("services") or {}
    is_overlay = path.name != "compose.yaml" and path.name not in ("embed-standalone.yaml", "host.yaml")
    if not is_overlay:
        return services
    effective: dict[str, dict] = {}
    for name, cfg in services.items():
        if name in base_services:
            effective[name] = _merge_service(base_services[name], cfg)
        else:
            effective[name] = cfg
    return effective


class DeploySecurityTests(unittest.TestCase):
    def test_all_compose_services_enforce_container_hardening(self) -> None:
        base_services = _load_yaml(DEPLOY / "compose.yaml")["services"]
        compose_files = sorted([*DEPLOY.glob("*.yaml"), *(DEPLOY / "profiles").glob("*.yaml")])
        self.assertTrue(compose_files)

        for path in compose_files:
            rel = path.relative_to(ROOT).as_posix()
            services = _effective_services(path, base_services)
            all_known = {**base_services, **services}
            for svc_name, cfg in services.items():
                label = f"{rel}:{svc_name}"
                net = cfg.get("network_mode")
                if isinstance(net, str) and net.startswith("service:"):
                    target = net.split(":", 1)[1]
                    self.assertIn(target, all_known, f"{label}: unknown network_mode target {target}")
                    self.assertEqual(
                        all_known[target].get("network_mode"),
                        "none",
                        f"{label}: service:{target} must share an air-gapped network_mode: none service",
                    )
                else:
                    self.assertEqual(net, "none", f"{label}: network_mode must be 'none' or air-gapped 'service:*'")
                self.assertEqual(cfg.get("pull_policy"), "never", f"{label}: pull_policy must be 'never'")
                self.assertIs(cfg.get("read_only"), True, f"{label}: read_only must be true")
                self.assertIn("ALL", cfg.get("cap_drop") or [], f"{label}: cap_drop must include ALL")
                self.assertIn(
                    "no-new-privileges:true",
                    cfg.get("security_opt") or [],
                    f"{label}: security_opt must include no-new-privileges:true",
                )
                user = str(cfg.get("user") or "").strip()
                self.assertTrue(user, f"{label}: explicit non-root user is required")
                self.assertFalse(
                    user in ("0", "root") or user.startswith(("0:", "root:")),
                    f"{label}: root user forbidden ({user})",
                )
                for limit_key in ("mem_limit", "pids_limit", "cpus", "stop_grace_period"):
                    self.assertIn(limit_key, cfg, f"{label}: missing resource/lifecycle limit {limit_key}")
                for tmp in cfg.get("tmpfs") or []:
                    self.assertNotIn("mode=1777", str(tmp), f"{label}: world-writable tmpfs forbidden ({tmp})")
                    self.assertIn("noexec", str(tmp), f"{label}: tmpfs must set noexec ({tmp})")
                    self.assertIn("nosuid", str(tmp), f"{label}: tmpfs must set nosuid ({tmp})")
                    self.assertIn("nodev", str(tmp), f"{label}: tmpfs must set nodev ({tmp})")

    def test_bridge_tmpfs_uses_parameterized_sender_uid_gid(self) -> None:
        for rel in ("deploy/embed.yaml", "deploy/embed-standalone.yaml"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("uid=${FS_SENDER_UID:-11002},gid=${FS_SENDER_GID:-33},mode=0700", text, rel)

    def test_dockerfile_bridge_multistage_and_healthcheck(self) -> None:
        text = (DEPLOY / "Dockerfile.bridge").read_text(encoding="utf-8")
        self.assertIn("AS builder", text)
        self.assertIn("AS runtime", text)
        self.assertIn("COPY ops/volume_images.py /opt/unidock/ops/volume_images.py", text)
        self.assertIn('RUN ["python3", "-B", "-c", "import adapters.host.sdk.bridge, jsonschema"]', text)
        self.assertIn("COPY --from=builder /opt/venv /opt/venv", text)
        self.assertIn("HEALTHCHECK", text)
        self.assertIn("USER 11002:33", text)
        self.assertIn("jsonschema==4.26.0", text)

    def test_dockerignore_excludes_secrets_caches_and_build_artifacts(self) -> None:
        lines = {
            ln.strip()
            for ln in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        }
        required = (
            ".env",
            ".env.*",
            "*.pem",
            "*.key",
            ".venv/",
            "__pycache__/",
            ".mypy_cache/",
            ".ruff_cache/",
            "target/",
            "tmp/",
            ".git/",
            "docs/",
            "learning/",
            "corpus/runs/",
            "corpus/unpacked/",
        )
        for entry in required:
            self.assertIn(entry, lines, f".dockerignore missing required exclusion: {entry}")

    def test_ops_and_cluster_scripts_enforce_container_hardening(self) -> None:
        volumes_py = (ROOT / "ops/volumes.py").read_text(encoding="utf-8")
        self.assertIn("--security-opt=no-new-privileges:true", volumes_py)
        self.assertIn("--pids-limit=", volumes_py)
        self.assertIn("--memory=", volumes_py)

        cluster_sh = (ROOT / "tests/cluster.sh").read_text(encoding="utf-8")
        self.assertIn("--cap-drop=ALL", cluster_sh)
        self.assertIn("--security-opt=no-new-privileges:true", cluster_sh)

        build_sh = (ROOT / "ops/build.sh").read_text(encoding="utf-8")
        self.assertIn("PG_IMAGE_DIGEST", build_sh)
        self.assertIn("RepoDigests", build_sh)

        start_sh = (DEPLOY / "start.sh").read_text(encoding="utf-8")
        self.assertIn("opts=(", start_sh)
        self.assertIn('"${opts[@]}"', start_sh)
        self.assertNotIn(" $opts", start_sh)

        verify_storage = (ROOT / "tests/verify-storage.sh").read_text(encoding="utf-8")
        self.assertNotIn("pdfinfo", verify_storage)
        self.assertIn("call_render_worker", verify_storage)


if __name__ == "__main__":
    unittest.main()
