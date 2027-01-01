"""Standalone CLI runner and contract verifier for detachable D12 domain extensions.

Zero regex imports; compatible with `extensions/ruff.toml` and `sys.addaudithook` regex checks.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import jsonschema
from adapters.extensions import DomainDocument, snapshot_to_domain_document, verify_seed_sql
from adapters.wire import encode

from extensions.estimates import (
    EstimateExtension,
    compact_v3_from_attached_v2,
    unidock_to_attached_v2,
    verify_estimate,
)
from extensions.procurement_reconcile import ProcurementReconcileExtension
from extensions.tz import TechnicalSpecExtension

_EXT_ROOT = Path(__file__).resolve().parent
_SUPPORTED_MODULES = ("estimates", "tz", "procurement_reconcile")


def _load_module(name: str):
    if name == "estimates":
        return EstimateExtension()
    if name == "tz":
        return TechnicalSpecExtension()
    if name == "procurement_reconcile":
        return ProcurementReconcileExtension()
    raise ValueError(f"unsupported_extension:{name}")


def _verify_one(name: str) -> dict[str, Any]:
    mod_dir = _EXT_ROOT / name
    errors: list[str] = []
    schema_path = mod_dir / "schema.json"
    model_path = mod_dir / "model.json"
    seed_path = mod_dir / "seed.sql"

    for label, p in (("schema.json", schema_path), ("model.json", model_path), ("seed.sql", seed_path)):
        if not p.is_file():
            errors.append(f"missing_{label}")
    if errors:
        return {"module": name, "ok": False, "errors": errors}

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    model_cfg = json.loads(model_path.read_text(encoding="utf-8"))
    if "weights" not in model_cfg or "weights_dir" not in model_cfg:
        errors.append("model_json_missing_weights_or_weights_dir")
    mod = _load_module(name)
    receipt = verify_seed_sql(mod.descriptor, seed_path.read_text(encoding="utf-8"))
    if not receipt.verified:
        errors.extend(receipt.errors)
    return {
        "module": name,
        "ok": not errors,
        "family": mod.descriptor.family,
        "version": mod.descriptor.version,
        "result_schema": mod.descriptor.result_schema,
        "spec_sha256": receipt.spec_sha256,
        "errors": errors,
    }


def _read_payload(input_path: str | None) -> dict[str, Any]:
    raw = (
        sys.stdin.read() if (input_path is None or input_path == "-") else Path(input_path).read_text(encoding="utf-8")
    )
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("input_must_be_json_object")
    return parsed


def _payload_to_document(payload: Mapping[str, Any]) -> DomainDocument:
    root: Mapping[str, Any] = payload["data"] if isinstance(payload.get("data"), Mapping) else payload
    if isinstance(root.get("document"), Mapping):
        return DomainDocument.from_mapping(root["document"])
    if isinstance(root.get("blocks"), list) and "doc_id" in root:
        return DomainDocument.from_mapping(root)
    if isinstance(root.get("parts"), list) and isinstance(root.get("items"), list):
        raw_summary = root.get("summary")
        summary: Mapping[str, Any] = raw_summary if isinstance(raw_summary, Mapping) else {}
        doc_id = str(root.get("doc_id") or summary.get("rev") or "doc")
        return snapshot_to_domain_document(
            doc_id,
            root["parts"],
            root["items"],
            family_id=str(root.get("family_id") or "unknown"),
            cohort=str(root.get("cohort") or "unknown"),
            source_sha=root.get("source_sha"),
        )
    raise ValueError("unrecognized_input_shape")


def _format_estimates_output(
    result_dict: dict[str, Any],
    *,
    fmt: str,
    run_verify: bool,
) -> dict[str, Any]:
    entities = result_dict.get("entities") or []
    verifications: list[dict[str, Any]] = []
    if run_verify:
        verifications = [verify_estimate(ent) for ent in entities]
    if fmt == "unidock":
        out = dict(result_dict)
        if run_verify:
            out["verifications"] = verifications
        return out
    attached = [unidock_to_attached_v2(ent) for ent in entities]
    envelope: dict[str, Any] = {"estimates": attached}
    if fmt == "compact_v3":
        compact = compact_v3_from_attached_v2(envelope)
        if run_verify:
            compact["verifications"] = verifications
        return compact
    if run_verify:
        envelope["verifications"] = verifications
    return envelope


def _run_analyze(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    mod_name: str = args.module
    fmt: str = args.format
    if fmt != "unidock" and mod_name != "estimates":
        raise ValueError(f"format_{fmt}_only_supported_for_estimates")
    doc = _payload_to_document(_read_payload(args.input))
    mod = _load_module(mod_name)
    res = mod.analyze(doc)
    res_dict = res.to_dict()

    schema = json.loads((_EXT_ROOT / mod_name / "schema.json").read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    for ent in res_dict.get("entities") or ():
        validator.validate(ent)

    if mod_name == "estimates":
        payload = _format_estimates_output(res_dict, fmt=fmt, run_verify=bool(args.verify))
    else:
        payload = res_dict
    return payload, 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Standalone D12 extensions verifier and analyzer CLI.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("verify", help="Validate schema.json, model.json, and seed.sql for all extensions.")
    p_an = sub.add_parser("analyze", help="Run a domain extension over DomainDocument or D18 snapshot JSON.")
    p_an.add_argument("--module", required=True, choices=_SUPPORTED_MODULES)
    p_an.add_argument("--input", default="-", help="Path to JSON input file, or '-' for stdin.")
    p_an.add_argument("--format", default="unidock", choices=("unidock", "attached_v2", "compact_v3"))
    p_an.add_argument("--verify", action="store_true", help="Run estimate verification (estimates only).")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "verify":
        results = [_verify_one(name) for name in _SUPPORTED_MODULES]
        ok = all(item["ok"] for item in results)
        sys.stdout.buffer.write(encode({"ok": ok, "modules": results}) + b"\n")
        return 0 if ok else 2
    try:
        output, code = _run_analyze(args)
    except (jsonschema.ValidationError, ValueError, KeyError, OSError, json.JSONDecodeError) as exc:
        sys.stdout.buffer.write(encode({"status": "error", "error": type(exc).__name__, "detail": str(exc)}) + b"\n")
        return 2
    sys.stdout.buffer.write(encode(output) + b"\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
