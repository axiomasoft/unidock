//! CLI argument parsing and execution for `unidock gc-snapshots` and `unidock storage-bloat`.

use anyhow::{Context, Result, ensure};
use serde_json::Value;
use sqlx::PgConnection;
use unidock_model::Error;
use unidock_pg::gc::{self, SnapshotGcPolicy};

/// Parse `unidock gc-snapshots` flags. Defaults fail-closed to `dry_run = true`.
pub fn parse_args(args: &[String]) -> Result<SnapshotGcPolicy> {
    let mut policy = SnapshotGcPolicy::default();
    let mut saw_dry_run = false;
    let mut saw_apply = false;
    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--dry-run" => {
                saw_dry_run = true;
                policy.dry_run = true;
                i += 1;
            }
            "--apply" => {
                saw_apply = true;
                policy.dry_run = false;
                i += 1;
            }
            "--older-than-days" => {
                let raw = args.get(i + 1).context(Error::BadSchema)?;
                policy.older_than_days = raw.parse::<u32>().context(Error::BadSchema)?;
                i += 2;
            }
            "--limit" => {
                let raw = args.get(i + 1).context(Error::BadSchema)?;
                policy.limit = raw.parse::<i32>().context(Error::BadSchema)?;
                i += 2;
            }
            _ => anyhow::bail!(Error::BadSchema),
        }
    }
    ensure!(!(saw_dry_run && saw_apply), Error::BadSchema);
    policy.validate()?;
    Ok(policy)
}

pub async fn run_gc_snapshots(db: &mut PgConnection, args: &[String]) -> Result<Value> {
    let policy = parse_args(args)?;
    let report = gc::compact_superseded(db, &policy).await?;
    Ok(serde_json::to_value(report)?)
}

pub async fn run_storage_bloat(db: &mut PgConnection) -> Result<Value> {
    let summary = gc::bloat_summary(db).await?;
    Ok(serde_json::to_value(summary)?)
}

#[cfg(test)]
mod tests {
    use super::parse_args;

    fn args(items: &[&str]) -> Vec<String> {
        items.iter().map(|s| (*s).to_owned()).collect()
    }

    #[test]
    fn defaults_to_dry_run_mode() {
        let p = parse_args(&[]).expect("default parse");
        assert!(p.dry_run);
        assert_eq!(p.older_than_days, 30);
        assert_eq!(p.limit, 100);
    }

    #[test]
    fn supports_explicit_apply_and_bounds() {
        let p = parse_args(&args(&[
            "--apply",
            "--older-than-days",
            "14",
            "--limit",
            "25",
        ]))
        .expect("apply parse");
        assert!(!p.dry_run);
        assert_eq!(p.older_than_days, 14);
        assert_eq!(p.limit, 25);
    }

    #[test]
    fn rejects_conflicting_or_invalid_flags() {
        assert!(parse_args(&args(&["--dry-run", "--apply"])).is_err());
        assert!(parse_args(&args(&["--unknown"])).is_err());
        assert!(parse_args(&args(&["--limit", "0"])).is_err());
        assert!(parse_args(&args(&["--older-than-days", "nope"])).is_err());
    }
}
