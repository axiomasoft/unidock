"""Exact Unlearning (`grant.revoked`) by `family_id`, tenant-LoRA, and family-level SISA."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
from pathlib import Path
import shutil
import time
from typing import Any

from adapters.wire import require

FORBIDDEN_APPROXIMATE_METHODS = frozenset({"GA", "GD", "KL", "NPO", "SCRUB", "INFLUENCE"})
TENANT_LORA_SLA_S = 1.0
DEFAULT_UNLEARN_SLA_S = 5.0
SISA_MIN_SHARDS = 4
SISA_MAX_SHARDS = 8
SISA_NUM_SLICES = 4
RETRAIN_FROM_V0_MAX_N = 5_000
SISA_MIN_N = 20_000


def reject_approximate_unlearning(method: str) -> None:
    """Fail closed on any forbidden approximate unlearning algorithm."""
    norm = str(method or "").strip().upper()
    if norm in FORBIDDEN_APPROXIMATE_METHODS:
        raise ValueError(f"approximate_unlearning_forbidden:{norm}")


def select_unlearning_strategy(
    dataset_size: int,
    *,
    is_tenant_lora: bool = False,
    sisa_shards: int = 8,
) -> str:
    """Choose provable exact unlearning strategy based on model layout and corpus size."""
    if dataset_size < 0:
        raise ValueError("negative_dataset_size")
    if is_tenant_lora:
        return "tenant_lora"
    if dataset_size < RETRAIN_FROM_V0_MAX_N:
        return "retrain_from_v0"
    if dataset_size >= SISA_MIN_N:
        require(SISA_MIN_SHARDS <= sisa_shards <= SISA_MAX_SHARDS, "sisa_shards_out_of_range")
        return "sisa"
    return "retrain_from_v0"


@dataclass(frozen=True)
class SisaUnlearnPlan:
    family_id: str
    num_shards: int
    num_slices: int
    shard_id: int
    affected_slice: int
    retrain_slices: int
    total_slices: int
    retrain_fraction: float
    surviving_rows: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "family_id": self.family_id,
            "num_shards": self.num_shards,
            "num_slices": self.num_slices,
            "shard_id": self.shard_id,
            "affected_slice": self.affected_slice,
            "affected_slices": [self.affected_slice],
            "retrain_slices": self.retrain_slices,
            "total_slices": self.total_slices,
            "retrain_fraction": self.retrain_fraction,
            "surviving_rows": self.surviving_rows,
        }


def _extract_plan_slices(plan: Mapping[str, Any]) -> list[int]:
    """Extract affected slice indices from either plural `affected_slices` or singular `affected_slice`."""
    plural = plan.get("affected_slices")
    if isinstance(plural, (list, tuple, set)):
        out = [int(x) for x in plural]
        if out:
            return out
    singular = plan.get("affected_slice")
    if singular is not None:
        return [int(singular)]
    return []


class SisaPartitioner:
    """Family-isolated SISA (`S in [4..8]`, `R = 4`) so each `family_id` stays in one shard/slice."""

    def __init__(self, *, num_shards: int = 8, num_slices: int = SISA_NUM_SLICES) -> None:
        if not (SISA_MIN_SHARDS <= num_shards <= SISA_MAX_SHARDS):
            raise ValueError("sisa_num_shards_must_be_4_to_8")
        if num_slices != SISA_NUM_SLICES:
            raise ValueError("sisa_num_slices_must_be_4")
        self.num_shards = int(num_shards)
        self.num_slices = int(num_slices)
        self._shards: dict[int, list[list[dict[str, Any]]]] = {
            s: [[] for _ in range(self.num_slices)] for s in range(self.num_shards)
        }
        self._family_loc: dict[str, tuple[int, int]] = {}

    def _assign_shard(self, family_id: str) -> int:
        return int(hashlib.sha256(family_id.encode("utf-8")).hexdigest()[:8], 16) % self.num_shards

    def _assign_slice(self, family_id: str) -> int:
        return int(hashlib.sha256(f"slice:{family_id}".encode("utf-8")).hexdigest()[:8], 16) % self.num_slices

    def add_rows(self, rows: Sequence[Mapping[str, Any]]) -> None:
        for row in rows:
            fam = str(row.get("family_id") or row.get("family") or "").strip()
            if not fam:
                raise ValueError("missing_family_id")
            if fam in self._family_loc:
                shard_id, slice_id = self._family_loc[fam]
            else:
                shard_id = self._assign_shard(fam)
                slice_id = self._assign_slice(fam)
                self._family_loc[fam] = (shard_id, slice_id)
            self._shards[shard_id][slice_id].append(dict(row))

    def locate_family(self, family_id: str) -> tuple[int, int]:
        if family_id not in self._family_loc:
            raise KeyError(f"unknown_family:{family_id}")
        return self._family_loc[family_id]

    def plan_unlearning(self, family_id: str) -> SisaUnlearnPlan:
        """Compute minimal exact SISA slice retraining plan for removing `family_id`."""
        shard_id, slice_id = self.locate_family(family_id)
        retrain_slices = self.num_slices - slice_id
        total_slices = self.num_shards * self.num_slices
        surviving = 0
        for s in range(self.num_shards):
            for r in range(self.num_slices):
                for row in self._shards[s][r]:
                    fam = str(row.get("family_id") or row.get("family") or "")
                    if fam != family_id:
                        surviving += 1
        return SisaUnlearnPlan(
            family_id=family_id,
            num_shards=self.num_shards,
            num_slices=self.num_slices,
            shard_id=shard_id,
            affected_slice=slice_id,
            retrain_slices=retrain_slices,
            total_slices=total_slices,
            retrain_fraction=round(retrain_slices / total_slices, 6),
            surviving_rows=surviving,
        )

    def plan_multi_unlearning(self, family_ids: Sequence[str]) -> dict[str, Any]:
        """Compute merged exact SISA retraining plan across multiple revoked families."""
        uniq = tuple(sorted({str(f) for f in family_ids if str(f)}))
        if not uniq:
            raise ValueError("empty_family_ids")
        plans = [self.plan_unlearning(fam).to_dict() for fam in uniq]
        if len(plans) == 1:
            return plans[0]
        merged_slices = sorted({s for p in plans for s in _extract_plan_slices(p)})
        earliest_by_shard: dict[int, int] = {}
        for p in plans:
            sid = int(p["shard_id"])
            for sl in _extract_plan_slices(p):
                earliest_by_shard[sid] = min(earliest_by_shard.get(sid, sl), sl)
        total_slices = self.num_shards * self.num_slices
        retrain_total = sum(self.num_slices - min_sl for min_sl in earliest_by_shard.values())
        revoked_set = set(uniq)
        surviving = sum(
            1
            for s in range(self.num_shards)
            for r in range(self.num_slices)
            for row in self._shards[s][r]
            if str(row.get("family_id") or row.get("family") or "") not in revoked_set
        )
        return {
            **plans[0],
            "affected_slices": merged_slices,
            "affected_shards": sorted(earliest_by_shard),
            "shard_retrain_starts": {str(k): v for k, v in sorted(earliest_by_shard.items())},
            "retrain_slices": retrain_total,
            "total_slices": total_slices,
            "retrain_fraction": round(retrain_total / total_slices, 6),
            "surviving_rows": surviving,
            "revoked_families": list(uniq),
            "per_family_plans": plans,
        }

    def expected_retrain_fraction(self) -> float:
        """Average fraction of slices retrained per random unlearning request: `(R + 1) / (2 * S * R)`."""
        return round((self.num_slices + 1) / (2.0 * self.num_shards * self.num_slices), 6)


@dataclass(frozen=True)
class ExactUnlearningReport:
    strategy: str
    revoked_key: str
    revoked_families: tuple[str, ...]
    disabled_versions: tuple[str, ...]
    rolled_back_to: dict[str, str]
    catalog_epoch: int
    sql_plan: tuple[str, ...]
    purged_caches: tuple[str, ...]
    originals_preserved: bool
    elapsed_s: float
    sla_limit_s: float
    sla_passed: bool
    sisa_plan: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "revoked_key": self.revoked_key,
            "revoked_families": list(self.revoked_families),
            "disabled_versions": list(self.disabled_versions),
            "rolled_back_to": dict(self.rolled_back_to),
            "catalog_epoch": self.catalog_epoch,
            "sql_plan": list(self.sql_plan),
            "purged_caches": list(self.purged_caches),
            "originals_preserved": self.originals_preserved,
            "elapsed_s": self.elapsed_s,
            "sla_limit_s": self.sla_limit_s,
            "sla_passed": self.sla_passed,
            "sisa_plan": self.sisa_plan,
        }


def _safe_purge_cache(target: Path, protected_roots: Sequence[Path]) -> bool:
    """Purge a derived cache directory/file while refusing to touch any D13 `originals` path."""
    resolved = target.resolve()
    for prot in protected_roots:
        prot_res = prot.resolve()
        if resolved == prot_res or prot_res in resolved.parents or resolved in prot_res.parents:
            raise ValueError(f"d13_keep_violation:{target}")
    if not target.exists():
        return False
    if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
    else:
        target.unlink()
    return True


class ExactUnlearningExecutor:
    """Execute provable `grant.revoked` unlearning across journal, Registry DAG, and caches."""

    def __init__(
        self,
        *,
        registry: Any,
        journal: Any,
        originals_dir: Path | None = None,
        derived_caches: Sequence[Path] = (),
        sisa_partitioner: SisaPartitioner | None = None,
    ) -> None:
        self.registry = registry
        self.journal = journal
        self.originals_dir = Path(originals_dir) if originals_dir is not None else None
        self.derived_caches = tuple(Path(p) for p in derived_caches)
        self.sisa_partitioner = sisa_partitioner

    def execute_revocation(
        self,
        *,
        grant_or_family: str,
        catalog: Mapping[str, Any],
        catalog_epoch: int,
        actor: str = "operator",
        dataset_size: int = 0,
        is_tenant_lora: bool = False,
        method: str = "exact",
    ) -> ExactUnlearningReport:
        reject_approximate_unlearning(method)
        start = time.monotonic()
        strategy = select_unlearning_strategy(dataset_size, is_tenant_lora=is_tenant_lora)
        sla_limit = TENANT_LORA_SLA_S if strategy == "tenant_lora" else DEFAULT_UNLEARN_SLA_S

        families = self.registry.resolve_families(grant_or_family)
        if not families:
            families = (grant_or_family,)
        # 1. Append revocation covering both the grant key and every resolved family_id.
        for fam in families:
            try:
                self.journal.revoke(grant_or_family, actor=actor, grant_id=grant_or_family, family=fam)
            except TypeError:
                self.journal.revoke(grant_or_family)
                break

        # 2. Disable all impacted versions and transitive DAG descendants.
        disabled = tuple(self.registry.disable(grant_or_family, catalog))

        # 3. Roll back every disabled catalog key to its nearest clean ancestor (up to v0).
        rolled_back: dict[str, str] = {}
        for key in disabled:
            target_ver = catalog[key]
            try:
                safe_parent = self.registry.rollback(target_ver, catalog)
                rolled_back[key] = safe_parent.version
            except ValueError:
                rolled_back[key] = "NONE_FAIL_CLOSED"

        # 4. Bump lib_gate.catalog_epoch and emit SQL cleanup plan for PG19.
        next_epoch = int(catalog_epoch) + 1
        sql_plan = (
            "UPDATE fs.lib_gate SET catalog_epoch = catalog_epoch + 1 WHERE singleton",
            "TRUNCATE fs.wrk_ocr_staging",
        )

        # 5. Purge derived caches/weights while strictly enforcing D13 `keep` on originals.
        protected = (self.originals_dir,) if self.originals_dir is not None else ()
        purged: list[str] = []
        for cache_path in self.derived_caches:
            if _safe_purge_cache(cache_path, protected):
                purged.append(str(cache_path))

        # 6. Optional SISA slice retraining plan for large corpora (N >= 20 000).
        sisa_plan_dict: dict[str, Any] | None = None
        if strategy == "sisa" and self.sisa_partitioner is not None:
            if hasattr(self.sisa_partitioner, "plan_multi_unlearning"):
                sisa_plan_dict = self.sisa_partitioner.plan_multi_unlearning(families)
            else:
                plans = [self.sisa_partitioner.plan_unlearning(fam).to_dict() for fam in families]
                if len(plans) == 1:
                    sisa_plan_dict = plans[0]
                else:
                    merged_slices = sorted({s for p in plans for s in _extract_plan_slices(p)})
                    sisa_plan_dict = {
                        **plans[0],
                        "affected_slices": merged_slices,
                        "revoked_families": list(families),
                    }

        elapsed = round(time.monotonic() - start, 6)
        return ExactUnlearningReport(
            strategy=strategy,
            revoked_key=grant_or_family,
            revoked_families=tuple(sorted(set(families))),
            disabled_versions=disabled,
            rolled_back_to=rolled_back,
            catalog_epoch=next_epoch,
            sql_plan=sql_plan,
            purged_caches=tuple(purged),
            originals_preserved=True,
            elapsed_s=elapsed,
            sla_limit_s=sla_limit,
            sla_passed=elapsed <= sla_limit,
            sisa_plan=sisa_plan_dict,
        )
