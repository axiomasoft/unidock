//! Republish only the immediate predecessor, under a new generation ID.
//! An old query cursor must never become valid again, even with no intake.
use super::*;

struct Previous {
    generation: i64,
    cut: i64,
    recipe: Vec<u8>,
    proof: Vec<u8>,
    members: i64,
}

impl Previous {
    async fn lock(db: &mut PgConnection, actor: &Permit, expected: i64) -> Result<Self> {
        crate::gate::lock_global_exclusive(db).await?;
        let row = query(
            "SELECT r.gen,r.cut,r.recipe::bytea,r.proof::bytea,r.storage_totals[1] AS members
             FROM lib_gate b JOIN srch_generation a ON a.gen=b.active_index
             JOIN srch_generation r ON r.gen=a.parent_gen
             WHERE b.ready AND b.epoch=$1 AND b.watermark=$2 AND b.active_index=$3
               AND a.state='published' AND r.state='retired' AND a.restored_from IS NULL
               AND a.built_by=$4 AND r.built_by=$4
               AND b.epoch=r.built_epoch AND b.watermark=r.built_watermark
               AND b.acl_epoch=r.built_acl AND b.incarnation_id=r.built_incarnation
               AND r.storage_totals IS NOT NULL
               AND nullif(current_setting('unidock.tenant',true),'') IS NULL
             FOR SHARE OF a,r",
        )
        .bind(actor.epoch)
        .bind(&actor.watermark)
        .bind(expected)
        .bind(&actor.source)
        .fetch_optional(db)
        .await?
        .context(Error::Stale)?;
        Ok(Self {
            generation: row.try_get("gen")?,
            cut: row.try_get("cut")?,
            recipe: row.try_get("recipe")?,
            proof: row.try_get("proof")?,
            members: row.try_get("members")?,
        })
    }

    async fn verify(
        &self,
        db: &mut PgConnection,
        p: &Permit,
        approved: ApprovedCommands,
    ) -> Result<()> {
        let eligible: (i64, i64) = sqlx::query_as(
            "SELECT count(*),count(*) FILTER(WHERE x.source=$2)
             FROM srch_index_member m JOIN lib_head h USING(snap) JOIN host_refs x USING(rev)
             JOIN lib_snapshot s USING(snap,rev)
             WHERE m.gen=$1 AND s.state='sealed' AND path_ok(x.rev) AND readable(h.snap)
               AND NOT EXISTS(SELECT FROM lib_part l WHERE l.snap=h.snap AND l.acl<>'acl')",
        )
        .bind(self.generation)
        .bind(&p.source)
        .fetch_one(&mut *db)
        .await?;
        ensure!(eligible.0 == self.members, Error::Stale);
        let rows = query(include_str!("../../sql/scope.sql"))
            .bind(&p.source)
            .bind(None::<&str>)
            .bind(None::<&str>)
            .fetch_all(&mut *db)
            .await?;
        let members: std::collections::BTreeSet<String> =
            query_scalar("SELECT snap::text FROM srch_index_member WHERE gen=$1")
                .bind(self.generation)
                .fetch_all(db)
                .await?
                .into_iter()
                .collect();
        let mut verified = 0;
        for row in rows {
            let Some(snap) = row.try_get::<Option<String>, _>("snap")? else {
                continue;
            };
            if members.contains(&snap) {
                let c: HostCommand = serde_json::from_value(row.try_get("command")?)?;
                ensure!(
                    row.try_get::<bool, _>("approved")?
                        && row.try_get::<bool, _>("usable")?
                        && approved.contains(&c.fingerprint_for(&p.source)),
                    Error::Denied
                );
                verified += 1;
            }
        }
        ensure!(verified == eligible.1, Error::Stale);
        Ok(())
    }

    async fn restore(&self, db: &mut PgConnection, p: &Permit, expected: i64) -> Result<i64> {
        let generation: i64 = query_scalar(
            "INSERT INTO srch_generation(recipe,cut,state,built_by,restored_from)
             VALUES($1,$2,'building',$3,$4) RETURNING gen",
        )
        .bind(&self.recipe)
        .bind(self.cut)
        .bind(&p.source)
        .bind(self.generation)
        .fetch_one(&mut *db)
        .await?;
        let count = query(
            "INSERT INTO srch_index_member SELECT $1,snap,entries,incomplete,proof,entry_gen
             FROM srch_index_member WHERE gen=$2",
        )
        .bind(generation)
        .bind(self.generation)
        .execute(&mut *db)
        .await?
        .rows_affected();
        ensure!(i64::try_from(count)? == self.members, Error::Corrupt);
        let proof = digest(&json!([
            "rollback-index/1",
            p.source,
            p.epoch,
            expected,
            generation,
            self.generation,
            self.cut,
            self.proof
        ]));
        query("SELECT switch_index($1,$2,$3)")
            .bind(p.epoch)
            .bind(generation)
            .bind(proof)
            .execute(db)
            .await?;
        p.check()?;
        Ok(generation)
    }
}

impl Library<'_> {
    pub async fn rollback_index(&self, db: &mut PgConnection, expected: i64) -> Result<i64> {
        let p = self.permit;
        p.check()?;
        ensure!(p.denied_anchors.is_empty(), Error::Denied);
        let approved = self.authorize_search(db).await?;
        let mut tx = db.begin().await?;
        let result = async {
            let previous = Previous::lock(&mut tx, p, expected).await?;
            previous.verify(&mut tx, p, approved).await?;
            p.check()?;
            previous.restore(&mut tx, p, expected).await
        }
        .await;
        match result {
            Ok(id) => {
                tx.commit().await?;
                Ok(id)
            }
            Err(err) => {
                tx.rollback().await?;
                Err(err)
            }
        }
    }
}
