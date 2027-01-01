//! Safe snapshot lifecycle compaction (GC) and bloat telemetry wrappers.
//! Fail-closed D13 default: `dry_run = true`.

use crate::*;
use serde::{Deserialize, Serialize};
use unidock_model::Error;

pub const DEFAULT_GC_OLDER_THAN_DAYS: u32 = 30;
pub const DEFAULT_GC_LIMIT: i32 = 100;
pub const MAX_GC_LIMIT: i32 = 10_000;
pub const MAX_GC_OLDER_THAN_DAYS: u32 = 36_500;

/// Typed fail-closed policy for `fs.compact_superseded_snapshots`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SnapshotGcPolicy {
    pub older_than_days: u32,
    pub limit: i32,
    pub dry_run: bool,
}

impl Default for SnapshotGcPolicy {
    fn default() -> Self {
        Self {
            older_than_days: DEFAULT_GC_OLDER_THAN_DAYS,
            limit: DEFAULT_GC_LIMIT,
            dry_run: true,
        }
    }
}

impl SnapshotGcPolicy {
    pub fn validate(&self) -> Result<()> {
        ensure!(
            self.older_than_days <= MAX_GC_OLDER_THAN_DAYS,
            Error::BadSchema
        );
        ensure!((1..=MAX_GC_LIMIT).contains(&self.limit), Error::BadSchema);
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SnapshotGcItem {
    pub snap: String,
    pub rev: String,
    pub prev_state: String,
    pub blocks_deleted: i64,
    pub bytes_reclaimed: i64,
    pub dry_run: bool,
    pub action: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SnapshotGcReport {
    pub schema: String,
    pub dry_run: bool,
    pub older_than_days: u32,
    pub limit: i32,
    pub snapshots_matched: usize,
    pub total_blocks: i64,
    pub total_bytes_reclaimed: i64,
    pub items: Vec<SnapshotGcItem>,
}

impl SnapshotGcReport {
    pub fn from_items(policy: SnapshotGcPolicy, items: Vec<SnapshotGcItem>) -> Self {
        let total_blocks = items.iter().map(|it| it.blocks_deleted).sum();
        let total_bytes_reclaimed = items.iter().map(|it| it.bytes_reclaimed).sum();
        let snapshots_matched = items.len();
        Self {
            schema: "snapshot-gc/1".to_owned(),
            dry_run: policy.dry_run,
            older_than_days: policy.older_than_days,
            limit: policy.limit,
            snapshots_matched,
            total_blocks,
            total_bytes_reclaimed,
            items,
        }
    }
}

/// Typed read-only projection of `fs.v_storage_bloat_summary`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct StorageBloatSummary {
    pub schema: String,
    pub retention_policy: String,
    pub active_head_snapshots: i64,
    pub sealed_non_head_snapshots: i64,
    pub superseded_snapshots: i64,
    pub quarantined_snapshots: i64,
    pub pruned_snapshots: i64,
    pub failed_snapshots: i64,
    pub building_snapshots: i64,
    pub active_head_blocks: i64,
    pub active_head_bytes: i64,
    pub reclaimable_blocks: i64,
    pub reclaimable_bytes: i64,
    pub total_bytes_reclaimed: i64,
    pub lib_block_table_bytes: i64,
    pub lib_block_index_bytes: i64,
    pub wrk_job_rows: i64,
    pub wrk_job_total_bytes: i64,
    pub wrk_attempt_rows: i64,
    pub wrk_attempt_total_bytes: i64,
    pub wrk_delivery_rows: i64,
    pub wrk_delivery_unacked_rows: i64,
    pub wrk_delivery_total_bytes: i64,
}

/// Invoke `fs.compact_superseded_snapshots` using `policy` (`dry_run = true` by default).
pub async fn compact_superseded(
    db: &mut PgConnection,
    policy: &SnapshotGcPolicy,
) -> Result<SnapshotGcReport> {
    compact(db, policy, false).await
}

/// Only failed payloads. Retain the snapshot identity and reason for rebuild.
pub async fn compact_failed(
    db: &mut PgConnection,
    policy: &SnapshotGcPolicy,
) -> Result<SnapshotGcReport> {
    ensure!(policy.older_than_days > 0, Error::BadSchema);
    compact(db, policy, true).await
}

async fn compact(
    db: &mut PgConnection,
    policy: &SnapshotGcPolicy,
    failed: bool,
) -> Result<SnapshotGcReport> {
    policy.validate()?;
    let older_than = format!("{} days", policy.older_than_days);
    let rows = query(if failed {
        "SELECT snap::text, rev::text, prev_state, blocks_deleted, bytes_reclaimed, dry_run, action
         FROM fs.compact_failed_snapshots($1::interval, $2::integer, $3::boolean)"
    } else {
        "SELECT snap::text, rev::text, prev_state, blocks_deleted, bytes_reclaimed, dry_run, action
         FROM fs.compact_superseded_snapshots($1::interval, $2::integer, $3::boolean)"
    })
    .bind(older_than)
    .bind(policy.limit)
    .bind(policy.dry_run)
    .fetch_all(&mut *db)
    .await?;

    let mut items = Vec::with_capacity(rows.len());
    for row in rows {
        items.push(SnapshotGcItem {
            snap: row.try_get("snap")?,
            rev: row.try_get("rev")?,
            prev_state: row.try_get("prev_state")?,
            blocks_deleted: row.try_get("blocks_deleted")?,
            bytes_reclaimed: row.try_get("bytes_reclaimed")?,
            dry_run: row.try_get("dry_run")?,
            action: row.try_get("action")?,
        });
    }
    Ok(SnapshotGcReport::from_items(*policy, items))
}

/// Fetch read-only bloat metrics from `fs.v_storage_bloat_summary`.
pub async fn bloat_summary(db: &mut PgConnection) -> Result<StorageBloatSummary> {
    let row = query(
        "SELECT retention_policy, active_head_snapshots, sealed_non_head_snapshots, \
                superseded_snapshots, quarantined_snapshots, pruned_snapshots, \
                failed_snapshots, building_snapshots, active_head_blocks, active_head_bytes, \
                reclaimable_blocks, reclaimable_bytes, total_bytes_reclaimed, \
                lib_block_table_bytes, lib_block_index_bytes, wrk_job_rows, \
                wrk_job_total_bytes, wrk_attempt_rows, wrk_attempt_total_bytes, \
                wrk_delivery_rows, wrk_delivery_unacked_rows, wrk_delivery_total_bytes \
         FROM fs.v_storage_bloat_summary",
    )
    .fetch_one(&mut *db)
    .await?;

    Ok(StorageBloatSummary {
        schema: "storage-bloat/1".to_owned(),
        retention_policy: row.try_get("retention_policy")?,
        active_head_snapshots: row.try_get("active_head_snapshots")?,
        sealed_non_head_snapshots: row.try_get("sealed_non_head_snapshots")?,
        superseded_snapshots: row.try_get("superseded_snapshots")?,
        quarantined_snapshots: row.try_get("quarantined_snapshots")?,
        pruned_snapshots: row.try_get("pruned_snapshots")?,
        failed_snapshots: row.try_get("failed_snapshots")?,
        building_snapshots: row.try_get("building_snapshots")?,
        active_head_blocks: row.try_get("active_head_blocks")?,
        active_head_bytes: row.try_get("active_head_bytes")?,
        reclaimable_blocks: row.try_get("reclaimable_blocks")?,
        reclaimable_bytes: row.try_get("reclaimable_bytes")?,
        total_bytes_reclaimed: row.try_get("total_bytes_reclaimed")?,
        lib_block_table_bytes: row.try_get("lib_block_table_bytes")?,
        lib_block_index_bytes: row.try_get("lib_block_index_bytes")?,
        wrk_job_rows: row.try_get("wrk_job_rows")?,
        wrk_job_total_bytes: row.try_get("wrk_job_total_bytes")?,
        wrk_attempt_rows: row.try_get("wrk_attempt_rows")?,
        wrk_attempt_total_bytes: row.try_get("wrk_attempt_total_bytes")?,
        wrk_delivery_rows: row.try_get("wrk_delivery_rows")?,
        wrk_delivery_unacked_rows: row.try_get("wrk_delivery_unacked_rows")?,
        wrk_delivery_total_bytes: row.try_get("wrk_delivery_total_bytes")?,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_policy_is_fail_closed_dry_run() {
        let policy = SnapshotGcPolicy::default();
        assert!(policy.dry_run);
        assert_eq!(policy.older_than_days, 30);
        assert_eq!(policy.limit, 100);
        assert!(policy.validate().is_ok());
    }

    #[test]
    fn policy_validation_rejects_out_of_bounds_values() {
        let bad_limit_zero = SnapshotGcPolicy {
            limit: 0,
            ..SnapshotGcPolicy::default()
        };
        assert!(bad_limit_zero.validate().is_err());

        let bad_limit_huge = SnapshotGcPolicy {
            limit: MAX_GC_LIMIT + 1,
            ..SnapshotGcPolicy::default()
        };
        assert!(bad_limit_huge.validate().is_err());

        let bad_days = SnapshotGcPolicy {
            older_than_days: MAX_GC_OLDER_THAN_DAYS + 1,
            ..SnapshotGcPolicy::default()
        };
        assert!(bad_days.validate().is_err());
    }

    #[test]
    fn report_aggregates_blocks_and_bytes_and_serializes() {
        let policy = SnapshotGcPolicy::default();
        let items = vec![
            SnapshotGcItem {
                snap: "s1".to_owned(),
                rev: "r1".to_owned(),
                prev_state: "superseded".to_owned(),
                blocks_deleted: 12,
                bytes_reclaimed: 4096,
                dry_run: true,
                action: "would_prune".to_owned(),
            },
            SnapshotGcItem {
                snap: "s2".to_owned(),
                rev: "r2".to_owned(),
                prev_state: "quarantined".to_owned(),
                blocks_deleted: 3,
                bytes_reclaimed: 1024,
                dry_run: true,
                action: "would_prune".to_owned(),
            },
        ];
        let report = SnapshotGcReport::from_items(policy, items);
        assert_eq!(report.schema, "snapshot-gc/1");
        assert!(report.dry_run);
        assert_eq!(report.snapshots_matched, 2);
        assert_eq!(report.total_blocks, 15);
        assert_eq!(report.total_bytes_reclaimed, 5120);
        let value = serde_json::to_value(&report).expect("serialize report");
        assert_eq!(value["total_bytes_reclaimed"], 5120);
    }
}
