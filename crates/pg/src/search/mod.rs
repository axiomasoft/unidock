//! G10. The caller holds the authority's shared lock through delivery.
//! The actor is the authenticated source in this offline installation.
use super::*;
use anyhow::Context;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use unidock_core::{Permit, PolicyGate};
use unidock_model::Error;

mod hybrid;
mod index;
mod page;
mod projection;
mod publication;
mod rollback;
mod scan;
pub use index::{Lookup, Mode};
pub use publication::stage;
pub use scan::Question;
pub use unidock_core::numbers::{ExtractedNumber, extract_numbers};

pub struct Library<'a> {
    pub permit: &'a Permit,
    pub policy: &'a dyn PolicyGate,
}

struct Scope {
    generation: Option<i64>,
    fingerprint: Vec<u8>,
    space: String,
    revisions: Vec<String>,
    // Already filtered by the same scope as this query, including empty snapshots.
    unindexed: Vec<String>,
    current: BTreeMap<String, Value>,
    unknown: bool,
}

type ApprovedCommands = std::collections::BTreeSet<Vec<u8>>;

impl Library<'_> {
    fn authorize_command(&self, c: &HostCommand) -> Result<Vec<u8>> {
        let p = self.permit;
        p.check()?;
        c.validate_bounded(MAX_ORIGINAL)?;
        let grant = self.policy.require(c, "search")?;
        ensure!(
            grant.epoch == p.epoch
                && grant.watermark == p.watermark
                && grant.source == p.source
                && grant.denied_anchors == p.denied_anchors,
            Error::Denied
        );
        grant.check()?;

        Ok(c.fingerprint_for(&p.source))
    }
    // The shared library permit serializes policy changes. Materialize
    // approved command digests before taking any catalog or scan locks.
    // The actual inventory and tag filter are read again under the guard.
    async fn authorize_search(&self, db: &mut PgConnection) -> Result<ApprovedCommands> {
        self.authorize_revisions(db, |_| true).await
    }

    async fn authorize_revisions(
        &self,
        db: &mut PgConnection,
        selected: impl Fn(&str) -> bool,
    ) -> Result<ApprovedCommands> {
        let p = self.permit;
        p.check()?;
        let rows = query(include_str!("../../sql/scope.sql"))
            .bind(&p.source)
            .bind(None::<&str>)
            .bind(None::<&str>)
            .fetch_all(db)
            .await?;
        let mut allowed = ApprovedCommands::new();
        for row in rows {
            if !row.try_get::<bool, _>("approved")? || !selected(row.try_get("rev")?) {
                continue;
            }
            let c: HostCommand = serde_json::from_value(row.try_get("command")?)?;
            allowed.insert(self.authorize_command(&c)?);
        }
        p.check()?;
        Ok(allowed)
    }
}

impl Library<'_> {
    async fn scope(
        &self,
        db: &mut PgConnection,
        approved_commands: &ApprovedCommands,
        tag: Option<&[String; 2]>,
    ) -> Result<Scope> {
        let p = self.permit;
        p.check()?;
        query("SELECT guard($1)")
            .bind(p.epoch)
            .execute(&mut *db)
            .await?;
        let (space, cut, generation): (String, i64, Option<i64>) = sqlx::query_as(
            "SELECT space::text,catalog_epoch,active_index FROM lib_gate WHERE watermark=$1 AND ready",
        )
        .bind(&p.watermark)
        .fetch_one(&mut *db)
        .await?;
        let rows = query(include_str!("../../sql/scope.sql"))
            .bind(&p.source)
            .bind(tag.map(|t| &t[0]))
            .bind(tag.map(|t| &t[1]))
            .fetch_all(&mut *db)
            .await?;
        let mut revisions = Vec::new();
        let mut heads = Vec::new();
        let mut unindexed = Vec::new();
        let mut current = BTreeMap::new();
        let mut latest = BTreeMap::new();
        let mut unknown = !p.denied_anchors.is_empty();
        for row in rows {
            let doc: String = row.try_get("doc")?;
            let rev: String = row.try_get("rev")?;
            let top: bool = row.try_get("latest")?;
            let approved: bool = row.try_get("approved")?;
            if !approved {
                continue;
            }
            // Missing bytes still need a genuine host identity. Only a
            // pre-authorized direct inventory entry can supply it.
            let c: HostCommand = serde_json::from_value(row.try_get("command")?)?;
            c.validate_bounded(MAX_ORIGINAL)?;
            ensure!(
                approved_commands.contains(&c.fingerprint_for(&p.source)),
                Error::Stale
            );

            let tagged: bool = row.try_get("tagged")?;
            if tagged {
                revisions.push(rev.clone());
            }
            if !row.try_get::<bool, _>("usable")? {
                unknown |= tagged;
                latest.remove(&doc);
                continue;
            }
            if top {
                latest.insert(doc.clone(), rev.clone());
            }
            let Some(snap) = row.try_get::<Option<String>, _>("snap")? else {
                continue;
            };
            if tagged {
                heads.push(snap.clone());
            }
            if !row.try_get::<bool, _>("indexed")? {
                if tagged {
                    unindexed.push(snap);
                }
                continue;
            }
            // Choose before filtering by term or tag.
            if let Some(newest) = latest.remove(&doc)
                && tagged
            {
                let stale = newest != rev;
                unknown |= stale || row.try_get::<bool, _>("incomplete")?;
                current.insert(
                    snap,
                    json!({"rev":rev,"title":c.external.object_key,"unindexed_latest":stale}),
                );
            }
        }
        unknown |= latest.values().any(|r| revisions.contains(r));
        let fingerprint = digest(&json!([
            "library/1",
            space,
            p.source,
            p.epoch,
            p.watermark,
            p.denied_anchors,
            cut,
            generation,
            revisions,
            heads
        ]));
        p.check()?;
        Ok(Scope {
            generation,
            fingerprint,
            space,
            revisions,
            unindexed,
            current,
            unknown,
        })
    }

    pub async fn tag(
        &self,
        db: &mut PgConnection,
        rev: &str,
        tag: [String; 2],
        shared: bool,
        key: &str,
        present: bool,
    ) -> Result<()> {
        ensure!(tag.iter().all(|v| id(v)) && id(key), Error::BadSchema);
        let approved = self.authorize_search(db).await?;
        let mut tx = db.begin().await?;
        crate::gate::lock_global_exclusive(&mut tx).await?;
        query("SELECT epoch FROM lib_gate")
            .execute(&mut *tx)
            .await?;
        let scope = self.scope(&mut tx, &approved, None).await?;
        ensure!(scope.revisions.iter().any(|r| r == rev), Error::Denied);
        query("SELECT tag_set($1,doc,rev,$3,$4,$5,$6,$7,$8) FROM lib_revision WHERE rev=$2")
            .bind(self.permit.epoch)
            .bind(rev)
            .bind(&tag[0])
            .bind(&tag[1])
            .bind(&self.permit.source)
            .bind(if shared { "shared" } else { "private" })
            .bind(hash(json!([self.permit.source, key]).to_string()))
            .bind(present)
            .execute(&mut *tx)
            .await?;
        self.permit.check()?;
        tx.commit().await?;
        Ok(())
    }
}
