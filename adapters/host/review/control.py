"""Thread-safe neutral ControlStore backing /v1/control/* endpoints with audit logging."""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema

from adapters.host.review.control_storage import build_storage_telemetry
from adapters.host.review.store import SnapshotArchiveReviewStore
from adapters.ocr.engines.tools_config import ToolsConfig
from adapters.providers import AgentFacade, MediaArtifact, SelectionPolicy

_ROOT = Path(__file__).resolve().parents[3]
_CONTROL_SCHEMA_PATH = _ROOT / "schemas/host/v1/control-api.json"
_TOOLS_SCHEMA_PATH = _ROOT / "schemas/providers/v1/tools-config.json"
_CONTROL_SCHEMA = json.loads(_CONTROL_SCHEMA_PATH.read_text(encoding="utf-8"))
_TOOLS_SCHEMA = json.loads(_TOOLS_SCHEMA_PATH.read_text(encoding="utf-8"))
_TOOLS_VALIDATOR = jsonschema.Draft202012Validator(_TOOLS_SCHEMA)

_BRANCH_SPECS = (
    ("critic_v2", "MultiTaskCellCriticV2", "Contour A (CPU)", 150, 15, 5000),
    ("l1_lora", "PP-OCRv6 LoRA", "Contour B (GPU)", 300, 25, 0),
)


@lru_cache(maxsize=32)
def _def_validator(def_name: str) -> jsonschema.Draft202012Validator:
    sub = {"$defs": _CONTROL_SCHEMA["$defs"], "$ref": f"#/$defs/{def_name}"}
    return jsonschema.Draft202012Validator(sub)


def _validate_def(def_name: str, payload: Mapping[str, Any]) -> None:
    errs = list(_def_validator(def_name).iter_errors(dict(payload)))
    if errs:
        raise ValueError(f"control_schema_invalid:{def_name}:{errs[0].message}")


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = (json.dumps(dict(data), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _append_jsonl_audit(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise ValueError("audit_log_symlink_forbidden")
    line = (json.dumps(dict(record), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, line)
        os.fsync(fd)
    finally:
        os.close(fd)


def _safe_logical_path(path: Path) -> str:
    """Return repo-relative label or basename without leaking host absolute directory paths."""
    try:
        return path.resolve().relative_to(_ROOT.resolve()).as_posix()
    except ValueError:
        return path.name


def _load_json_if_exists(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.is_file() or path.is_symlink():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else None


class ControlStore:
    """Thread-safe file-backed neutral control store; never mutates deploy/tools.example.json."""

    def __init__(
        self,
        review_store: SnapshotArchiveReviewStore,
        *,
        template_tools_config: Path = _ROOT / "deploy/tools.example.json",
        runtime_tools_config: Path = _ROOT / "target/runtime/tools-active.json",
        audit_report_path: Path = _ROOT / "target/reports/corpus-synthesis-audit.json",
        matrix_report_path: Path = _ROOT / "target/reports/ocr-matrix.json",
        learning_workspace: Path = _ROOT / "learning/workspace",
        run_store_dir: Path = _ROOT / "target/runs",
        audit_log_path: Path | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.review_store = review_store
        self.template_tools_config = Path(template_tools_config)
        self.runtime_tools_config = Path(runtime_tools_config)
        self.audit_report_path = Path(audit_report_path)
        self.matrix_report_path = Path(matrix_report_path)
        self.learning_workspace = Path(learning_workspace)
        self.run_store_dir = Path(run_store_dir)
        self.audit_log_path = (
            Path(audit_log_path)
            if audit_log_path is not None
            else self.runtime_tools_config.parent / "control-audit.jsonl"
        )

    def _active_tools_path(self) -> tuple[Path, bool]:
        if self.runtime_tools_config.is_file() and not self.runtime_tools_config.is_symlink():
            return self.runtime_tools_config, True
        return self.template_tools_config, False

    def _load_raw_tools_config(self) -> tuple[dict[str, Any], Path, bool]:
        path, is_override = self._active_tools_path()
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError("missing_tools_config")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("tools_config_must_be_object")
        return raw, path, is_override

    def _save_runtime_tools_config(self, raw: dict[str, Any]) -> None:
        if raw.get("schema") == "tools-config/2":
            errs = list(_TOOLS_VALIDATOR.iter_errors(raw))
            if errs:
                raise ValueError(f"tools_config_invalid:{errs[0].message}")
        # Validate fail-closed invariants via ToolsConfig before writing.
        ToolsConfig.from_dict(raw)
        _atomic_write_json(self.runtime_tools_config, raw)

    def _record_audit(self, action: str, actor: str, details: Mapping[str, Any]) -> None:
        _append_jsonl_audit(
            self.audit_log_path,
            {
                "ts": datetime.now(UTC).isoformat(),
                "action": action,
                "actor": actor,
                "details": dict(details),
            },
        )

    def get_audit_summary(self) -> dict[str, Any]:
        raw = _load_json_if_exists(self.audit_report_path)
        if raw is None:
            return {
                "schema": "control-audit/1",
                "available": False,
                "total": 0,
                "passed": 0,
                "failed": 0,
                "by_format": {},
                "rows": [],
            }
        by_fmt: dict[str, dict[str, int]] = {}
        for fmt, stats in sorted((raw.get("by_format") or {}).items()):
            if not isinstance(stats, Mapping):
                continue
            by_fmt[str(fmt)] = {
                "total": int(stats.get("total", 0)),
                "passed": int(stats.get("passed", 0)),
                "failed": int(stats.get("failed", 0)),
                "missing_blocks": int(stats.get("missing_blocks", 0)),
                "critical_mismatches": int(stats.get("critical_mismatches", 0)),
                "topology_diffs": int(stats.get("topology_diffs", 0)),
                "native_gaps": int(stats.get("native_gaps", 0)),
            }
        rows: list[dict[str, Any]] = []
        for row in raw.get("rows") or ():
            if not isinstance(row, Mapping):
                continue
            raw_diag = row.get("diagnostics")
            diag = raw_diag if isinstance(raw_diag, Mapping) else {}
            iou = diag.get("page_set_iou")
            cdm = diag.get("cdm")
            rows.append(
                {
                    "code": str(row.get("code") or ""),
                    "format": str(row.get("format") or ""),
                    "ref_status": str(row.get("ref_status") or ""),
                    "passed": bool(row.get("passed", False)),
                    "matched": int(row.get("matched", 0)),
                    "missing_blocks": int(row.get("missing_blocks", 0)),
                    "extra_blocks": int(row.get("extra_blocks", 0)),
                    "critical_mismatches": int(row.get("critical_mismatches", 0)),
                    "topology_diffs": int(row.get("topology_diffs", 0)),
                    "native_gaps": [str(g) for g in (row.get("native_gaps") or ())],
                    "page_set_iou": float(iou) if isinstance(iou, (int, float)) else None,
                    "cdm": float(cdm) if isinstance(cdm, (int, float)) else None,
                }
            )
        return {
            "schema": "control-audit/1",
            "available": True,
            "total": int(raw.get("total", len(rows))),
            "passed": int(raw.get("passed", sum(1 for r in rows if r["passed"]))),
            "failed": int(raw.get("failed", sum(1 for r in rows if not r["passed"]))),
            "by_format": by_fmt,
            "rows": rows,
        }

    def get_providers(self) -> dict[str, Any]:
        with self._lock:
            raw, path, is_override = self._load_raw_tools_config()
            cfg = ToolsConfig.from_dict(raw)
            bundle = cfg.agent_bundle
            if bundle is None:
                raise RuntimeError("agent_bundle_unavailable")
            facade = AgentFacade(bundle)
            disabled = set(cfg.synthesis.disabled_tools)
            profiles_out: list[dict[str, Any]] = []
            for pid, prof in sorted(bundle.profiles.items(), key=lambda kv: (kv[1].priority, kv[0])):
                try:
                    drv = facade.drivers.get(prof.driver)
                    avail, unavail_reason = drv.is_available(prof)
                except KeyError:
                    avail, unavail_reason = False, f"unknown_driver:{prof.driver}"
                hard_off = pid in disabled or prof.driver in disabled
                profiles_out.append(
                    {
                        "profile_id": pid,
                        "driver": prof.driver,
                        "kind": prof.kind,
                        "enabled": bool(prof.enabled),
                        "model": prof.model,
                        "model_family": prof.model_family,
                        "effort": prof.effort,
                        "privacy_tier": prof.privacy_tier,
                        "cost_tier": prof.cost_tier,
                        "priority": int(prof.priority),
                        "available": bool(avail),
                        "unavailable_reason": unavail_reason,
                        "hard_disabled": hard_off,
                        "capabilities": list(prof.capabilities),
                    }
                )
            return {
                "schema": "control-providers/1",
                "config_schema": cfg.config_schema,
                "source_path": _safe_logical_path(path),
                "is_runtime_override": is_override,
                "cascade_scheme": cfg.cascade_scheme.value,
                "preferred_agent": cfg.preferred_agent,
                "agent_grant": bool(cfg.agent_grant),
                "pdf_ocr_enabled": bool(cfg.pdf_ocr_enabled),
                "physical_deletion_enabled": bool(cfg.physical_deletion_enabled),
                "disabled_tools": sorted(disabled),
                "profiles": profiles_out,
            }

    def update_profile(self, profile_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        _validate_def("profile_update_request", payload)
        actor = str(payload.get("actor") or "").strip()
        if not actor:
            raise ValueError("actor_required")
        with self._lock:
            raw, _, _ = self._load_raw_tools_config()
            updated = copy.deepcopy(raw)
            agents = updated.get("agents")
            if not isinstance(agents, dict) or profile_id not in agents:
                raise FileNotFoundError(f"unknown_profile:{profile_id}")
            prof = agents[profile_id]
            disabled = set((updated.get("synthesis") or {}).get("disabled_tools") or ())
            if payload.get("enabled") is True and (profile_id in disabled or prof.get("driver") in disabled):
                raise ValueError(f"profile_hard_disabled:{profile_id}")
            changes: dict[str, Any] = {}
            if "enabled" in payload:
                prof["enabled"] = bool(payload["enabled"])
                changes["enabled"] = prof["enabled"]
            if "model" in payload:
                prof["model"] = str(payload["model"])
                changes["model"] = prof["model"]
            if "effort" in payload:
                prof["effort"] = payload["effort"]
                changes["effort"] = prof["effort"]
            self._save_runtime_tools_config(updated)
            self._record_audit("update_profile", actor, {"profile_id": profile_id, "changes": changes})
            return self.get_providers()

    def update_settings(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        _validate_def("settings_update_request", payload)
        actor = str(payload.get("actor") or "").strip()
        if not actor:
            raise ValueError("actor_required")
        if payload.get("physical_deletion_enabled") is True:
            raise ValueError("physical_deletion_locked_off")
        with self._lock:
            raw, _, _ = self._load_raw_tools_config()
            updated = copy.deepcopy(raw)
            gates = dict(updated.get("gates") or {})
            changes: dict[str, Any] = {}
            if "agent_grant" in payload:
                updated["agent_grant"] = bool(payload["agent_grant"])
                changes["agent_grant"] = updated["agent_grant"]
            if "pdf_ocr_enabled" in payload:
                gates["pdf_ocr_enabled"] = bool(payload["pdf_ocr_enabled"])
                changes["pdf_ocr_enabled"] = gates["pdf_ocr_enabled"]
            if "physical_deletion_enabled" in payload:
                gates["physical_deletion_enabled"] = False
                changes["physical_deletion_enabled"] = False
            updated["gates"] = gates
            if "cascade_scheme" in payload:
                updated["cascade_scheme"] = str(payload["cascade_scheme"])
                changes["cascade_scheme"] = updated["cascade_scheme"]
            if "preferred_agent" in payload:
                updated["preferred_agent"] = str(payload["preferred_agent"])
                changes["preferred_agent"] = updated["preferred_agent"]
            self._save_runtime_tools_config(updated)
            self._record_audit("update_settings", actor, {"changes": changes})
            return self.get_providers()

    def _build_matrix_view(self, *, dry_run: bool, write_report: bool) -> dict[str, Any]:
        with self._lock:
            raw, _, _ = self._load_raw_tools_config()
            cfg = ToolsConfig.from_dict(raw)
            bundle = cfg.agent_bundle
            if bundle is None:
                raise RuntimeError("agent_bundle_unavailable")
            facade = AgentFacade(bundle)
            listing = self.review_store.list_documents()
            combos_out: list[dict[str, Any]] = []
            for combo in bundle.benchmark_matrix:
                prof = bundle.profiles.get(combo.agent_profile)
                if prof is None:
                    combos_out.append(
                        {
                            **combo.to_dict(),
                            "driver": "",
                            "model": "",
                            "model_family": "",
                            "effort": None,
                            "enabled": False,
                            "eligible": False,
                            "failure_status": "unknown_profile",
                            "rejections": [],
                        }
                    )
                    continue
                probe = MediaArtifact(
                    artifact_id="matrix-probe", address={"combo": combo.combo_id}, packing_mode="cell"
                )
                dec = facade.select(combo.task_id, probe, SelectionPolicy(preferred_profile=prof.profile_id))
                combos_out.append(
                    {
                        **combo.to_dict(),
                        "driver": prof.driver,
                        "model": prof.model,
                        "model_family": prof.model_family,
                        "effort": prof.effort,
                        "enabled": bool(prof.enabled),
                        "eligible": bool(dec.ok),
                        "failure_status": dec.failure_status,
                        "rejections": [list(r) for r in dec.rejections],
                    }
                )
            approved = int(listing["approved"])
            total = int(listing["total"])
            view = {
                "schema": "control-matrix/1",
                "dry_run": bool(dry_run),
                "gold_approved_count": approved,
                "total_snapshots": total,
                "formal_eval_ready": approved > 0,
                "report_path": _safe_logical_path(self.matrix_report_path)
                if (write_report or self.matrix_report_path.is_file())
                else None,
                "combinations": combos_out,
            }
            if write_report:
                report_payload = {
                    "schema": "ocr-matrix/1",
                    "dry_run": bool(dry_run),
                    "gold_gate": {
                        "total_snapshots": total,
                        "gold_approved": approved,
                        "eligible_for_formal_eval": approved > 0,
                    },
                    "combinations": combos_out,
                }
                _atomic_write_json(self.matrix_report_path, report_payload)
            return view

    def get_benchmark_matrix(self) -> dict[str, Any]:
        return self._build_matrix_view(dry_run=True, write_report=False)

    def run_benchmark_matrix(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        _validate_def("benchmark_run_request", payload)
        actor = str(payload.get("actor") or "").strip()
        if not actor:
            raise ValueError("actor_required")
        dry_run = bool(payload.get("dry_run", True))
        with self._lock:
            if not dry_run:
                listing = self.review_store.list_documents()
                if int(listing["approved"]) == 0:
                    raise ValueError("formal_benchmark_requires_human_approved_gold")
            view = self._build_matrix_view(dry_run=dry_run, write_report=True)
            self._record_audit("run_benchmark_matrix", actor, {"dry_run": dry_run, "total": view["total_snapshots"]})
            return view

    def get_training_status(self) -> dict[str, Any]:
        summaries = self.review_store.list_training_summaries()
        gold_verified = silver = disputed = validation_count = training_eligible = 0
        families: set[str] = set()
        train_families: set[str] = set()
        cohort_ok = True
        for item in summaries:
            st = item["status"]
            fam = item["family_id"]
            if fam:
                families.add(fam)
            if st == "gold_verified" and item["human_verified"] is True and item["reviewer"]:
                gold_verified += 1
            elif st == "disputed":
                disputed += 1
            else:
                silver += 1
            cohort = item["cohort"]
            if cohort == "validation":
                validation_count += 1
            elif cohort == "train" and st == "gold_verified" and item["human_verified"] is True:
                training_eligible += 1
                if fam:
                    train_families.add(fam)
            elif cohort not in ("train", "validation", "holdout"):
                cohort_ok = False

        ws_state = _load_json_if_exists(self.learning_workspace / "state.json") or {}
        branches: list[dict[str, Any]] = []
        for br_id, model_name, contour, min_real, min_fams, min_syn in _BRANCH_SPECS:
            reasons: list[str] = []
            if training_eligible < min_real:
                reasons.append(f"insufficient_train_gold:{training_eligible}<{min_real}")
            if len(train_families) < min_fams:
                reasons.append(f"insufficient_train_families:{len(train_families)}<{min_fams}")
            if min_syn > 0:
                reasons.append(f"synthetic_rows_required:{min_syn}")
            branches.append(
                {
                    "branch": br_id,
                    "model_name": model_name,
                    "contour": contour,
                    "ready": not reasons,
                    "min_real_rows": min_real,
                    "min_families": min_fams,
                    "min_synthetic_rows": min_syn,
                    "current_real_rows": training_eligible,
                    "current_families": len(train_families),
                    "reasons": reasons,
                }
            )
        return {
            "schema": "control-training/1",
            "fixed_fallback_ocr": "tesseract-best",
            "total_snapshots": len(summaries),
            "gold_verified": gold_verified,
            "silver": silver,
            "disputed": disputed,
            "unique_families": len(families),
            "validation_cohort_count": validation_count,
            "cohort_isolation_ok": cohort_ok,
            "training_eligible_gold": training_eligible,
            "catalog_epoch": int(ws_state.get("catalog_epoch", 1)),
            "registered_models": len(ws_state.get("catalog") or {}),
            "branches": branches,
        }

    def get_storage_telemetry(self) -> dict[str, Any]:
        payload = build_storage_telemetry(self.run_store_dir)
        _validate_def("storage_view", payload)
        return payload
