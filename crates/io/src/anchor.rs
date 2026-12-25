//! PITR fork & rollback detection anchor persisted with `fsync` on the independent policy volume.
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::fs::{self, File};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use unidock_model::{Error, hash};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PitrAnchor {
    pub v: u8,
    pub space: String,
    pub incarnation_id: String,
    pub timeline_id: i32,
    pub acl_epoch: i64,
    pub sha256: String,
}

impl PitrAnchor {
    pub fn new(space: String, incarnation_id: String, timeline_id: i32, acl_epoch: i64) -> Self {
        let mut a = Self {
            v: 1,
            space,
            incarnation_id,
            timeline_id,
            acl_epoch,
            sha256: String::new(),
        };
        a.sha256 = a.compute_digest();
        a
    }

    pub fn compute_digest(&self) -> String {
        hash(format!(
            "pitr-anchor/1|{}|{}|{}|{}",
            self.space, self.incarnation_id, self.timeline_id, self.acl_epoch
        ))
    }

    pub fn verify_integrity(&self) -> Result<()> {
        ensure!(
            self.v == 1
                && !self.space.is_empty()
                && !self.incarnation_id.is_empty()
                && self.timeline_id >= 1
                && self.acl_epoch >= 1
                && self.sha256 == self.compute_digest(),
            Error::Journal
        );
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AnchorCheck {
    Ok,
    AdvanceNeeded { timeline_id: i32, acl_epoch: i64 },
    ForkDetected { reason: &'static str },
}

/// Compares the persisted policy-volume anchor against live PostgreSQL 19 state.
/// Any space/incarnation mismatch, timeline fork/regression, or `acl_epoch` rollback fails closed.
pub fn verify_against_live(
    anchor: &PitrAnchor,
    live_space: &str,
    live_incarnation_id: &str,
    live_timeline_id: i32,
    live_acl_epoch: i64,
) -> AnchorCheck {
    if anchor.verify_integrity().is_err() {
        return AnchorCheck::ForkDetected {
            reason: "anchor_corrupt",
        };
    }
    if anchor.space != live_space {
        return AnchorCheck::ForkDetected {
            reason: "space_mismatch",
        };
    }
    if anchor.incarnation_id != live_incarnation_id {
        return AnchorCheck::ForkDetected {
            reason: "incarnation_mismatch",
        };
    }
    if live_timeline_id < anchor.timeline_id {
        return AnchorCheck::ForkDetected {
            reason: "timeline_regressed",
        };
    }
    if live_timeline_id > anchor.timeline_id {
        return AnchorCheck::ForkDetected {
            reason: "timeline_forked",
        };
    }
    if live_acl_epoch < anchor.acl_epoch {
        return AnchorCheck::ForkDetected {
            reason: "acl_epoch_rollback",
        };
    }
    if live_acl_epoch > anchor.acl_epoch {
        return AnchorCheck::AdvanceNeeded {
            timeline_id: live_timeline_id,
            acl_epoch: live_acl_epoch,
        };
    }
    AnchorCheck::Ok
}

/// Atomically writes `anchor.json`: sibling temp file -> `write_all` -> `sync_all` -> `rename`
/// -> parent directory `sync_all`, removing the temp file on any error.
pub fn write_anchor(path: &Path, anchor: &PitrAnchor) -> Result<()> {
    anchor.verify_integrity()?;
    let parent = path.parent().context("anchor parent dir")?;
    let tmp = parent.join(format!(
        ".{}.tmp.{}",
        path.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("anchor"),
        crate::nonce()?
    ));
    let payload = serde_json::to_vec_pretty(&json!({
        "v": anchor.v,
        "space": anchor.space,
        "incarnation_id": anchor.incarnation_id,
        "timeline_id": anchor.timeline_id,
        "acl_epoch": anchor.acl_epoch,
        "sha256": anchor.sha256,
    }))?;
    let write_res = (|| -> Result<()> {
        let mut f = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&tmp)?;
        f.write_all(&payload)?;
        f.sync_all()?;
        drop(f);
        fs::rename(&tmp, path)?;
        let dir = File::open(parent)?;
        dir.sync_all()?;
        Ok(())
    })();
    if write_res.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    write_res
}

pub fn read_anchor(path: &Path) -> Result<PitrAnchor> {
    let raw = fs::read(path).context(Error::Journal)?;
    let val: Value = serde_json::from_slice(&raw).context(Error::Journal)?;
    let obj = val.as_object().context(Error::Journal)?;
    ensure!(obj.len() == 6, Error::Journal);
    let anchor = PitrAnchor {
        v: u8::try_from(
            obj.get("v")
                .and_then(Value::as_u64)
                .context(Error::Journal)?,
        )
        .context(Error::Journal)?,
        space: obj
            .get("space")
            .and_then(Value::as_str)
            .context(Error::Journal)?
            .to_owned(),
        incarnation_id: obj
            .get("incarnation_id")
            .and_then(Value::as_str)
            .context(Error::Journal)?
            .to_owned(),
        timeline_id: i32::try_from(
            obj.get("timeline_id")
                .and_then(Value::as_i64)
                .context(Error::Journal)?,
        )
        .context(Error::Journal)?,
        acl_epoch: obj
            .get("acl_epoch")
            .and_then(Value::as_i64)
            .context(Error::Journal)?,
        sha256: obj
            .get("sha256")
            .and_then(Value::as_str)
            .context(Error::Journal)?
            .to_owned(),
    };
    anchor.verify_integrity()?;
    Ok(anchor)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn anchor_write_verify_and_detects_fork_and_rollback() {
        let base = std::env::var("TMPDIR")
            .map(std::path::PathBuf::from)
            .unwrap_or_else(|_| {
                std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../tmp")
            })
            .join(format!("fs-anchor-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(&base).unwrap();
        let path = base.join("anchor.json");

        let a = PitrAnchor::new("sp1".into(), "inc1".into(), 1, 5);
        write_anchor(&path, &a).unwrap();
        let loaded = read_anchor(&path).unwrap();
        assert_eq!(loaded, a);

        assert_eq!(
            verify_against_live(&loaded, "sp1", "inc1", 1, 5),
            AnchorCheck::Ok
        );
        assert_eq!(
            verify_against_live(&loaded, "sp1", "inc1", 1, 6),
            AnchorCheck::AdvanceNeeded {
                timeline_id: 1,
                acl_epoch: 6
            }
        );
        assert_eq!(
            verify_against_live(&loaded, "sp1", "inc1", 2, 5),
            AnchorCheck::ForkDetected {
                reason: "timeline_forked"
            }
        );
        assert_eq!(
            verify_against_live(&loaded, "sp1", "inc1", 1, 4),
            AnchorCheck::ForkDetected {
                reason: "acl_epoch_rollback"
            }
        );
        assert_eq!(
            verify_against_live(&loaded, "sp1", "inc2", 1, 5),
            AnchorCheck::ForkDetected {
                reason: "incarnation_mismatch"
            }
        );

        let _ = fs::remove_dir_all(&base);
    }
}
