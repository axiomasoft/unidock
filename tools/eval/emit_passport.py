"""Signed release-quality-passport/1 emitter and offline Ed25519 verifier.

Embeds:
  - in-toto Statement v1 / SLSA v1.2 attestation envelope
  - CycloneDX ML-BOM + Croissant metadata
  - 7 mandatory blocks: provenance, cohort_isolation_proof, chaos_and_mutation_gate,
    comparator_meta_eval, annotation_iaa_audit, disaggregated_metrics_and_ci,
    known_blind_spots
  - Offline Ed25519 signature over canonical SHA-256 payload digest
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jsonschema
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[2]
_PASSPORT_SCHEMA_PATH = ROOT / "schemas/eval/v1/release-quality-passport.json"
_VALIDATOR = jsonschema.Draft202012Validator(json.loads(_PASSPORT_SCHEMA_PATH.read_bytes()))

MANDATORY_BLOCKS: tuple[str, ...] = (
    "provenance",
    "cohort_isolation_proof",
    "chaos_and_mutation_gate",
    "comparator_meta_eval",
    "annotation_iaa_audit",
    "disaggregated_metrics_and_ci",
    "known_blind_spots",
)


def _canonical_bytes(obj: Mapping[str, Any]) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def generate_ed25519_keypair() -> tuple[str, str]:
    """Generate a PEM-encoded Ed25519 (private_key_pem, public_key_pem) pair."""
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    pub_pem = (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    return priv_pem, pub_pem


def _build_attestation_envelope(
    verdict: Mapping[str, Any],
    *,
    verdict_digest: str,
    protocol_version: str,
    admitted: bool,
) -> dict[str, Any]:
    return {
        "_type": "https://in-toto.io/Statement/v1",
        "predicateType": "https://slsa.dev/provenance/v1.2",
        "subject": [{"name": "unidock-release-evaluation", "digest": {"sha256": verdict_digest}}],
        "predicate": {
            "buildType": "urn:unidock:eval-acceptance:v2",
            "protocolVersion": protocol_version,
            "admitted": admitted,
            "stops": list(verdict.get("stops", [])),
        },
    }


def _build_ml_bom(protocol_version: str) -> dict[str, Any]:
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "croissant_metadata": {
            "@context": "https://mlcommons.org/croissant/1.0",
            "name": "unidock-eval-benchmark",
            "version": protocol_version,
            "license": "internal-non-pii",
        },
        "components": [
            {"type": "data", "name": "reference-snapshot-protocol", "version": "1"},
            {"type": "application", "name": "tools.chaos_gen", "version": "1"},
            {"type": "application", "name": "tools.eval.comparator", "version": "2"},
        ],
    }


def build_passport_payload(
    verdict: Mapping[str, Any],
    *,
    passport_id: str | None = None,
    mutation_report: Mapping[str, Any] | None = None,
    meta_eval_report: Mapping[str, Any] | None = None,
    chaos_report: Mapping[str, Any] | None = None,
    known_blind_spots: Mapping[str, Any] | None = None,
    protocol_version: str = "E10/2",
    created_at: str | None = None,
) -> dict[str, Any]:
    """Assemble unsigned release-quality-passport/1 payload with all 7 mandatory blocks."""
    ts = created_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    verdict_digest = hashlib.sha256(_canonical_bytes(verdict)).hexdigest()
    pid = passport_id or f"passport-{verdict_digest[:12]}"
    admitted = bool(verdict.get("admitted", False))

    mut_block = dict(mutation_report) if mutation_report is not None else dict(verdict.get("mutation_gate", {}))
    meta_block = (
        dict(meta_eval_report) if meta_eval_report is not None else dict(verdict.get("comparator_meta_eval", {}))
    )
    chaos_block = dict(chaos_report) if chaos_report is not None else {}
    iaa_block = (
        dict(verdict["four_channel_iaa"])
        if "four_channel_iaa" in verdict
        else {"legacy_krippendorff": verdict.get("krippendorff_alpha", {})}
    )
    blind_spots_block = (
        dict(known_blind_spots)
        if known_blind_spots is not None
        else {
            "items": [
                "sim-to-real gap between analytical warp and physical camera captures",
                "small deterministic strata (xml:4, container:5) certified separately",
            ],
            "offline_external_backends_absent": True,
        }
    )
    return {
        "schema": "release-quality-passport/1",
        "passport_id": pid,
        "created_at": ts,
        "admitted": admitted,
        "attestation": _build_attestation_envelope(
            verdict, verdict_digest=verdict_digest, protocol_version=protocol_version, admitted=admitted
        ),
        "ml_bom": _build_ml_bom(protocol_version),
        "provenance": {
            "protocol_version": protocol_version,
            "verdict_schema": verdict.get("schema", "d15-acceptance-verdict/1"),
            "verdict_sha256": verdict_digest,
            "generated_at": ts,
        },
        "cohort_isolation_proof": {
            "family_overlap_count": int(verdict.get("family_overlap_count", 0)),
            "dev_eval_leak_count": int(verdict.get("dev_eval_leak_count", 0)),
            "strata": dict(verdict.get("strata", {})),
            "unverified_identity_count": int(verdict.get("unverified_identity_count", 0)),
        },
        "chaos_and_mutation_gate": {"chaos_batch": chaos_block, "mutation_gate": mut_block},
        "comparator_meta_eval": meta_block,
        "annotation_iaa_audit": iaa_block,
        "disaggregated_metrics_and_ci": {
            "cluster_bootstrap": verdict.get("cluster_bootstrap", {}),
            "clopper_pearson_critical": verdict.get("clopper_pearson_critical", {}),
            "diagnostics": verdict.get("diagnostics", {}),
            "ppi": verdict.get("ppi", {}),
            "eprocess": verdict.get("eprocess", {}),
            "gatekeeping": verdict.get("gatekeeping", {}),
        },
        "known_blind_spots": blind_spots_block,
    }


def sign_passport(
    payload: Mapping[str, Any],
    private_key_pem: str | None = None,
    *,
    key_id: str | None = None,
) -> dict[str, Any]:
    """Sign canonical SHA-256 digest of passport payload with Ed25519."""
    body = {k: v for k, v in payload.items() if k != "signature"}
    for block in MANDATORY_BLOCKS:
        if block not in body:
            raise ValueError(f"missing_mandatory_passport_block:{block}")

    if private_key_pem is None:
        priv = Ed25519PrivateKey.generate()
    else:
        loaded = serialization.load_pem_private_key(private_key_pem.encode("ascii"), password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise ValueError("signing_key_must_be_ed25519")
        priv = loaded

    pub_pem = (
        priv.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    kid = key_id or hashlib.sha256(pub_pem.encode("ascii")).hexdigest()[:16]
    digest = hashlib.sha256(_canonical_bytes(body)).hexdigest()
    sig_b64 = base64.b64encode(priv.sign(digest.encode("ascii"))).decode("ascii")

    signed = {
        **body,
        "signature": {
            "algorithm": "Ed25519",
            "key_id": kid,
            "public_key_pem": pub_pem,
            "payload_sha256": digest,
            "signature_b64": sig_b64,
        },
    }
    errors = list(_VALIDATOR.iter_errors(signed))
    if errors:
        raise ValueError(f"release-quality-passport/1 schema error: {errors[0].message}")
    return signed


def verify_passport(
    passport: Mapping[str, Any],
    *,
    public_key_pem: str | None = None,
    allow_self_signed: bool = False,
) -> dict[str, Any]:
    """Validate schema, all 7 mandatory blocks, payload SHA-256, and Ed25519 signature."""
    errors = list(_VALIDATOR.iter_errors(dict(passport)))
    if errors:
        return {"ok": False, "error": f"schema_error:{errors[0].message}"}

    sig = passport["signature"]
    body = {k: v for k, v in passport.items() if k != "signature"}
    expected_digest = hashlib.sha256(_canonical_bytes(body)).hexdigest()
    if sig["payload_sha256"] != expected_digest:
        return {"ok": False, "error": "payload_sha256_mismatch"}

    if public_key_pem is None:
        if not allow_self_signed:
            return {"ok": False, "error": "unpinned_public_key"}
        pem_to_use = str(sig["public_key_pem"])
    else:
        if public_key_pem.strip() != str(sig["public_key_pem"]).strip():
            return {"ok": False, "error": "public_key_pin_mismatch"}
        pem_to_use = public_key_pem

    try:
        pub = serialization.load_pem_public_key(pem_to_use.encode("ascii"))
        if not isinstance(pub, Ed25519PublicKey):
            return {"ok": False, "error": "public_key_not_ed25519"}
        pub.verify(base64.b64decode(sig["signature_b64"]), expected_digest.encode("ascii"))
    except (InvalidSignature, ValueError) as exc:
        return {"ok": False, "error": f"invalid_signature:{exc.__class__.__name__}"}

    return {
        "ok": True,
        "passport_id": passport["passport_id"],
        "key_id": sig["key_id"],
        "payload_sha256": expected_digest,
        "admitted": bool(passport["admitted"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Emit or verify signed release-quality-passport/1.json.")
    parser.add_argument("verdict", nargs="?", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--signing-key", type=Path, default=None)
    parser.add_argument("--public-key", type=Path, default=None)
    parser.add_argument("--mutations-json", type=Path, default=None)
    parser.add_argument("--meta-eval-json", type=Path, default=None)
    parser.add_argument("--chaos-json", type=Path, default=None)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--verify-file", type=Path, default=None)
    parser.add_argument("--allow-self-signed", action="store_true")
    args = parser.parse_args(argv)

    if args.verify_file is not None:
        doc = json.loads(args.verify_file.read_text(encoding="utf-8"))
        pub_pem = args.public_key.read_text(encoding="utf-8") if args.public_key else None
        res = verify_passport(doc, public_key_pem=pub_pem, allow_self_signed=bool(args.allow_self_signed))
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["ok"] else 2

    if args.verdict is None:
        parser.error("verdict path or --verify-file is required")

    verdict = json.loads(args.verdict.read_text(encoding="utf-8"))
    mut = json.loads(args.mutations_json.read_text(encoding="utf-8")) if args.mutations_json else None
    meta = json.loads(args.meta_eval_json.read_text(encoding="utf-8")) if args.meta_eval_json else None
    chaos = json.loads(args.chaos_json.read_text(encoding="utf-8")) if args.chaos_json else None
    payload = build_passport_payload(
        verdict,
        mutation_report=mut,
        meta_eval_report=meta,
        chaos_report=chaos,
    )
    priv_pem = args.signing_key.read_text(encoding="utf-8") if args.signing_key else None
    signed = sign_passport(payload, private_key_pem=priv_pem)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(signed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.verify:
        expected_pub = (
            args.public_key.read_text(encoding="utf-8")
            if args.public_key
            else str(signed["signature"]["public_key_pem"])
        )
        vres = verify_passport(signed, public_key_pem=expected_pub)
        print(json.dumps(vres, ensure_ascii=False))
        return 0 if vres["ok"] else 2
    print(json.dumps({"passport_id": signed["passport_id"], "admitted": signed["admitted"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
