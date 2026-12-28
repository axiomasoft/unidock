"""Build/training provenance collection and offline Ed25519 manifest attestation."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from adapters.wire import encode, sha

from .io_utils import sha256_file

ROOT = Path(__file__).resolve().parents[2]

__all__ = [
    "collect_runtime_provenance",
    "sign_manifest_attestation",
    "verify_manifest_attestation",
]


def _best_effort_git_rev(repo_root: Path = ROOT) -> str:
    """Resolve current HEAD commit hash offline from .git files without spawning subprocess."""
    dot_git = repo_root / ".git"
    if dot_git.is_file():
        raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        if raw.startswith("gitdir:"):
            gd = Path(raw.split(":", 1)[1].strip())
            dot_git = gd if gd.is_absolute() else (repo_root / gd).resolve()
    head_path = dot_git / "HEAD"
    if not head_path.is_file():
        return "unknown"
    head = head_path.read_text(encoding="utf-8", errors="replace").strip()
    if not head.startswith("ref:"):
        return head[:40] if head else "unknown"
    ref_name = head.split(":", 1)[1].strip()
    ref_file = dot_git / ref_name
    if ref_file.is_file():
        return ref_file.read_text(encoding="utf-8", errors="replace").strip()[:40]
    packed = dot_git / "packed-refs"
    if packed.is_file():
        for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line or line.startswith(("#", "^")):
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1] == ref_name:
                return parts[0][:40]
    return "unknown"


def _optional_file_sha(path: Path) -> str | None:
    if path.is_file() and not path.is_symlink():
        return sha256_file(path)
    return None


def collect_runtime_provenance(
    *,
    trainer_spec_sha256: str | None = None,
    hyperparams: Mapping[str, Any] | None = None,
    metrics_summary: Mapping[str, Any] | None = None,
    eval_report_sha256: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect deterministic build/training provenance metadata for model manifests."""
    req_a = ROOT / "engines/learning/requirements-contour-a.txt"
    req_cpu = ROOT / "engines/learning/requirements-cpu.txt"
    req_sha = _optional_file_sha(req_a) or _optional_file_sha(req_cpu)
    prov: dict[str, Any] = {
        "git_rev": _best_effort_git_rev(ROOT),
        "requirements_sha256": req_sha,
        "method_lock_sha256": _optional_file_sha(ROOT / "engines/ocr/method.lock"),
        "trainer_spec_sha256": trainer_spec_sha256,
        "hyperparams": dict(hyperparams) if hyperparams else {},
        "metrics_summary": dict(metrics_summary) if metrics_summary else {},
        "eval_report_sha256": eval_report_sha256,
    }
    if extra:
        for k, v in extra.items():
            prov[str(k)] = v
    return prov


def sign_manifest_attestation(
    manifest_body: Mapping[str, Any],
    private_key_pem: str,
    *,
    key_id: str | None = None,
) -> dict[str, Any]:
    """Create an offline Ed25519 attestation block over canonical manifest bytes."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    loaded = serialization.load_pem_private_key(private_key_pem.encode("ascii"), password=None)
    if not isinstance(loaded, Ed25519PrivateKey):
        raise ValueError("attestation_key_must_be_ed25519")
    pub_pem = (
        loaded.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    kid = key_id or hashlib.sha256(pub_pem.encode("ascii")).hexdigest()[:16]
    clean = {k: v for k, v in manifest_body.items() if k != "attestation"}
    digest = sha(encode(clean))
    sig_b64 = base64.b64encode(loaded.sign(digest.encode("ascii"))).decode("ascii")
    return {
        "algorithm": "Ed25519",
        "key_id": kid,
        "public_key_pem": pub_pem,
        "payload_sha256": digest,
        "signature_b64": sig_b64,
    }


def verify_manifest_attestation(
    manifest: Mapping[str, Any],
    *,
    public_key_pem: str,
) -> dict[str, Any]:
    """Verify Ed25519 manifest attestation fail-closed against a pinned public key."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    att = manifest.get("attestation")
    if not isinstance(att, Mapping):
        return {"ok": False, "error": "missing_attestation"}
    if not public_key_pem or not public_key_pem.strip():
        return {"ok": False, "error": "unpinned_public_key"}
    if public_key_pem.strip() != str(att.get("public_key_pem") or "").strip():
        return {"ok": False, "error": "public_key_pin_mismatch"}
    clean = {k: v for k, v in manifest.items() if k != "attestation"}
    expected_digest = sha(encode(clean))
    if att.get("payload_sha256") != expected_digest:
        return {"ok": False, "error": "payload_sha256_mismatch"}
    try:
        pub = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
        if not isinstance(pub, Ed25519PublicKey):
            return {"ok": False, "error": "public_key_not_ed25519"}
        pub.verify(base64.b64decode(str(att["signature_b64"])), expected_digest.encode("ascii"))
    except (InvalidSignature, KeyError, ValueError) as exc:
        return {"ok": False, "error": f"invalid_signature:{exc.__class__.__name__}"}
    return {"ok": True, "key_id": att.get("key_id"), "payload_sha256": expected_digest}
