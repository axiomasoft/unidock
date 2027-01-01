//! Pin the source's read set while unrelated catalog entries keep changing.
//! Only a successfully staged value can be submitted to Library::publish.
use super::*;
use projection::Task;

const RECIPE: &str = "simple/1:literal-256:utf8:cell-or-text";

struct Plan {
    space: String,
    source: String,
    epoch: i64,
    incarnation: String,
    acl_epoch: i64,
    carried: i64,
    watermark: String,
    tags: Option<i64>,
    cut: i64,
    previous: Option<i64>,
    heads: Vec<(String, String)>,
}

pub struct Staged {
    plan: Plan,
    generation: i64,
    proof: Vec<u8>,
}

// A tag on a newly arrived document is outside this cut.
async fn tags(
    db: &mut PgConnection,
    source: &str,
    heads: &[(String, String)],
) -> Result<Option<i64>> {
    let revisions: Vec<_> = heads.iter().map(|(rev, _)| rev).collect();
    Ok(query_scalar(
        "SELECT max(t.seq) FROM lib_tag t
         WHERE (t.author=$1 OR t.visibility='shared')
         AND EXISTS (SELECT FROM host_refs x WHERE x.source=$1 AND x.doc=t.doc
                     AND x.rev=ANY($2::text[]) AND (t.rev IS NULL OR t.rev=x.rev))",
    )
    .bind(source)
    .bind(revisions)
    .fetch_one(db)
    .await?)
}

impl Plan {
    fn check(&self, p: &Permit) -> Result<()> {
        p.check()?;
        ensure!(
            p.source == self.source
                && p.epoch == self.epoch
                && p.watermark == self.watermark
                && p.denied_anchors.is_empty(),
            Error::Denied
        );
        Ok(())
    }

    async fn capture(db: &mut PgConnection, p: Permit) -> Result<(Self, i64)> {
        p.check()?;
        ensure!(p.denied_anchors.is_empty(), Error::Denied);
        let mut tx = db.begin().await?;
        query("SELECT guard($1)")
            .bind(p.epoch)
            .execute(&mut *tx)
            .await?;
        let gate = query(
            "SELECT space::text,catalog_epoch,active_index,incarnation_id::text,acl_epoch
             FROM lib_gate WHERE watermark=$1 AND ready
             AND nullif(current_setting('unidock.tenant',true),'') IS NULL",
        )
        .bind(&p.watermark)
        .fetch_optional(&mut *tx)
        .await?
        .context(Error::Stale)?;
        let cut: i64 = gate.try_get("catalog_epoch")?;
        let previous: Option<i64> = gate.try_get("active_index")?;
        let rows = query(include_str!("../../sql/scope.sql"))
            .bind(&p.source)
            .bind(None::<&str>)
            .bind(None::<&str>)
            .fetch_all(&mut *tx)
            .await?;
        let mut heads = Vec::new();
        for row in rows {
            if row.try_get::<bool, _>("approved")?
                && row.try_get::<bool, _>("usable")?
                && let Some(snap) = row.try_get::<Option<String>, _>("snap")?
            {
                heads.push((row.try_get("rev")?, snap));
            }
        }
        let tags = tags(&mut tx, &p.source, &heads).await?;
        let generation: i64 = query_scalar(
            "INSERT INTO srch_generation(recipe,cut,state,built_by) VALUES($1,$2,'building',$3) RETURNING gen",
        )
        .bind(sha(RECIPE))
        .bind(cut)
        .bind(&p.source)
        .fetch_one(&mut *tx)
        .await?;
        // Never load another source's payload. Retain its eligible references.
        let carried = query(
            "INSERT INTO srch_index_member SELECT $1,m.snap,m.entries,
                   m.incomplete OR g.storage_totals IS NULL,m.proof,m.entry_gen
            FROM srch_index_member m JOIN lib_head h USING(snap) JOIN host_refs x USING(rev)
            JOIN srch_generation g ON g.gen=m.entry_gen
            WHERE m.gen=$2 AND x.source<>$3 AND path_ok(x.rev) AND readable(h.snap)",
        )
        .bind(generation)
        .bind(previous)
        .bind(&p.source)
        .execute(&mut *tx)
        .await?
        .rows_affected();
        p.check()?;
        tx.commit().await?;
        Ok((
            Self {
                space: gate.try_get("space")?,
                source: p.source,
                epoch: p.epoch,
                incarnation: gate.try_get("incarnation_id")?,
                acl_epoch: gate.try_get("acl_epoch")?,
                carried: i64::try_from(carried)?,
                watermark: p.watermark,
                tags,
                cut,
                previous,
                heads,
            },
            generation,
        ))
    }

    async fn check_head(
        &self,
        db: &mut PgConnection,
        rev: &str,
        snap: &str,
    ) -> Result<(String, bool)> {
        sqlx::query_as(
            "SELECT encode(s.manifest,'hex'),s.inventory<>'complete' FROM lib_snapshot s
            JOIN lib_head h USING(snap,rev) CROSS JOIN lib_gate g
            WHERE s.snap=$1 AND s.rev=$2 AND g.active_index IS NOT DISTINCT FROM $3
            AND g.watermark=$4 AND g.space::text=$5 AND g.catalog_epoch >= $6
            AND g.incarnation_id::text=$7 AND g.acl_epoch=$8
            AND s.state='sealed' AND readable(s.snap) AND path_ok(s.rev)
            AND NOT EXISTS (SELECT FROM lib_part p WHERE p.snap=s.snap AND p.acl<>'acl')",
        )
        .bind(snap)
        .bind(rev)
        .bind(self.previous)
        .bind(&self.watermark)
        .bind(&self.space)
        .bind(self.cut)
        .bind(&self.incarnation)
        .bind(self.acl_epoch)
        .fetch_optional(db)
        .await?
        .context(Error::Stale)
    }

    // Reuse an immutable snapshot only through the previously active recipe.
    async fn reuse(
        &self,
        db: &mut PgConnection,
        generation: i64,
        snap: &str,
    ) -> Result<Option<Vec<u8>>> {
        Ok(query_scalar(
            "INSERT INTO srch_index_member SELECT $1,m.snap,m.entries,m.incomplete,m.proof,m.entry_gen
             FROM srch_index_member m JOIN srch_generation g ON g.gen=m.entry_gen
             WHERE m.gen=$2 AND m.snap=$3 AND g.recipe=$4 AND g.storage_totals IS NOT NULL AND g.state IN ('published','retired')
             RETURNING proof::bytea")
            .bind(generation).bind(self.previous).bind(snap).bind(sha(RECIPE))
            .fetch_optional(db).await?)
    }

    async fn stage_head(
        &self,
        db: &mut PgConnection,
        policy: &dyn PolicyGate,
        rev: &str,
        snap: &str,
        generation: i64,
    ) -> Result<Vec<u8>> {
        let mut index = 0i64;
        let mut out = projection::Projection::default();
        loop {
            let permit = policy.library()?;
            self.check(&permit)?;
            let (source, c, _) = binding(db, rev).await?;
            ensure!(source == self.source, Error::Denied);
            let p = policy.require(&c, "search")?;
            self.check(&p)?;
            let mut tx = db.begin().await?;
            query("SELECT guard($1)")
                .bind(p.epoch)
                .execute(&mut *tx)
                .await?;
            let (manifest, partial) = self.check_head(&mut tx, rev, snap).await?;
            permit.check()?;
            p.check()?;
            let proof = if index == 0
                && out.blocks == 0
                && let Some(proof) = self.reuse(&mut tx, generation, snap).await?
            {
                Some(proof)
            } else if project_batch(
                &mut tx,
                &self.space,
                &p,
                snap,
                generation,
                &mut index,
                &mut out,
            )
            .await?
            {
                let incomplete = out.incomplete() || partial;
                let proof = digest(&json!([
                    snap,
                    manifest,
                    out.count(),
                    incomplete,
                    generation
                ]));
                query("INSERT INTO srch_index_member VALUES($1,$2,$3,$4,$5,$1)")
                    .bind(generation)
                    .bind(snap)
                    .bind(out.count())
                    .bind(incomplete)
                    .bind(&proof)
                    .execute(&mut *tx)
                    .await?;
                Some(proof)
            } else {
                None
            };
            p.check()?;
            permit.check()?;
            tx.commit().await?;
            if let Some(proof) = proof {
                return Ok(proof);
            }
        }
    }
}

async fn project_batch(
    db: &mut PgConnection,
    space: &str,
    p: &Permit,
    snap: &str,
    generation: i64,
    index: &mut i64,
    out: &mut projection::Projection,
) -> Result<bool> {
    let parts: Vec<(String, String)> = sqlx::query_as(
        "SELECT part::text,state FROM lib_part WHERE snap=$1 AND ordinal>=$2 ORDER BY ordinal LIMIT 128")
        .bind(snap).bind(*index).fetch_all(&mut *db).await?;
    let finished = parts.len() < 128;
    let mut budget = 32;
    for (part, state) in parts {
        let before = out.blocks;
        if budget <= 0
            || !out
                .advance(db, space, p, snap, &part, Task::Index(generation))
                .await?
        {
            return Ok(false);
        }
        budget -= (out.blocks - before).max(1);
        out.end_part();
        out.set_incomplete(state == "gap");
        *index += 1;
    }
    Ok(finished)
}

pub async fn stage(db: &mut PgConnection, policy: &dyn PolicyGate) -> Result<Staged> {
    let (plan, generation) = Plan::capture(db, policy.library()?).await?;
    let mut proofs = Vec::new();
    for (rev, snap) in &plan.heads {
        proofs.push(plan.stage_head(db, policy, rev, snap, generation).await?);
    }
    let proof = digest(&json!([
        generation,
        plan.previous,
        plan.cut,
        plan.source,
        plan.epoch,
        plan.space,
        plan.acl_epoch,
        plan.incarnation,
        plan.watermark,
        plan.tags,
        plan.carried,
        plan.heads,
        proofs
    ]));
    Ok(Staged {
        plan,
        generation,
        proof,
    })
}

impl Staged {
    async fn switch(self, tx: &mut PgConnection, approved: ApprovedCommands) -> Result<i64> {
        let plan = self.plan;
        crate::gate::lock_global_exclusive(tx).await?;
        query("SELECT guard($1)")
            .bind(plan.epoch)
            .execute(&mut *tx)
            .await?;
        let valid: bool = query_scalar(
            "SELECT EXISTS(SELECT FROM lib_gate WHERE ready AND active_index IS NOT DISTINCT FROM $1
             AND watermark=$2 AND space::text=$3 AND catalog_epoch >= $4
             AND incarnation_id::text=$5 AND acl_epoch=$6
             AND nullif(current_setting('unidock.tenant',true),'') IS NULL)")
            .bind(plan.previous).bind(&plan.watermark).bind(&plan.space).bind(plan.cut)
            .bind(&plan.incarnation).bind(plan.acl_epoch)
            .fetch_one(&mut *tx).await?;
        ensure!(
            valid && tags(tx, &plan.source, &plan.heads).await? == plan.tags,
            Error::Stale
        );
        let wanted: BTreeMap<_, _> = plan.heads.iter().map(|(rev, snap)| (rev, snap)).collect();
        let rows = query(include_str!("../../sql/scope.sql"))
            .bind(&plan.source)
            .bind(None::<&str>)
            .bind(None::<&str>)
            .fetch_all(&mut *tx)
            .await?;
        let mut count = 0;
        for row in rows {
            let rev: String = row.try_get("rev")?;
            let Some(snap) = wanted.get(&rev) else {
                continue;
            };
            let c: HostCommand = serde_json::from_value(row.try_get("command")?)?;
            ensure!(
                row.try_get::<bool, _>("approved")?
                    && row.try_get::<bool, _>("usable")?
                    && row.try_get::<Option<String>, _>("snap")?.as_ref() == Some(*snap)
                    && approved.contains(&c.fingerprint_for(&plan.source)),
                Error::Stale
            );
            count += 1;
        }
        ensure!(count == plan.heads.len(), Error::Stale);
        query("SELECT gen FROM srch_generation WHERE gen=$1 AND cut=$2 AND state='building' FOR UPDATE")
            .bind(self.generation).bind(plan.cut).fetch_one(&mut *tx).await?;
        let snaps: Vec<_> = plan.heads.iter().map(|(_, snap)| snap).collect();
        let expected_count = i64::try_from(count)?;
        let valid: bool = query_scalar(
            "WITH expected AS (SELECT snap,entries FROM srch_index_member WHERE gen=$1 AND entry_gen=gen),
             actual AS (SELECT snap,count(*) AS n FROM srch_entry WHERE gen=$1 GROUP BY snap)
             SELECT (SELECT count(*) FROM srch_index_member WHERE gen=$1 AND snap=ANY($2::text[]))=$3
             AND (SELECT count(*) FROM srch_index_member WHERE gen=$1)=$4
             AND NOT EXISTS (SELECT FROM expected FULL JOIN actual USING(snap)
                 WHERE entries IS DISTINCT FROM coalesce(n,0))")
            .bind(self.generation)
            .bind(snaps)
            .bind(expected_count)
            .bind(expected_count + plan.carried)
            .fetch_one(&mut *tx)
            .await?;
        ensure!(valid, Error::Corrupt);
        query("SELECT switch_index($1,$2,$3)")
            .bind(plan.epoch)
            .bind(self.generation)
            .bind(self.proof)
            .execute(&mut *tx)
            .await?;
        Ok(self.generation)
    }
}

impl Library<'_> {
    pub async fn publish(&self, db: &mut PgConnection, staged: Staged) -> Result<i64> {
        staged.plan.check(self.permit)?;
        let wanted: std::collections::BTreeSet<_> = staged
            .plan
            .heads
            .iter()
            .map(|(rev, _)| rev.as_str())
            .collect();
        let approved = self
            .authorize_revisions(db, |rev| wanted.contains(rev))
            .await?;
        let mut tx = db.begin().await?;
        let result = staged.switch(&mut tx, approved).await.and_then(|gen_id| {
            self.permit.check()?;
            Ok(gen_id)
        });
        // A competing builder must release its exclusive gate before returning,
        // even if the caller leaves this connection idle after a stale error.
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
