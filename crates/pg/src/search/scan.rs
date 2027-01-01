use super::*;
use projection::Task;
use unidock_model::Error;

#[derive(Serialize, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Question {
    pub term: String,
    pub tag: Option<[String; 2]>,
}

impl Library<'_> {
    pub async fn start(&self, db: &mut PgConnection, q: &Question) -> Result<String> {
        ensure!(
            !q.term.is_empty()
                && q.term.len() <= 4096
                && !q.term.contains('\0')
                && q.tag.iter().flatten().all(|v| id(v)),
            Error::BadSchema
        );
        let p = self.permit;
        let approved = self.authorize_search(db).await?;
        let mut tx = db.begin().await?;
        let scope = self.scope(&mut tx, &approved, q.tag.as_ref()).await?;
        let id: String = query_scalar("SELECT gen_random_uuid()::text")
            .fetch_one(&mut *tx)
            .await?;
        let criteria =
            json!({"question":q,"scope":hex::encode(scope.fingerprint),"rule":"literal/1"});
        query("SELECT start_scan($1,$2,$3,$4,'literal-1',$5,$6::text[]::ident[],$7)")
            .bind(p.epoch)
            .bind(&id)
            .bind(&p.source)
            .bind(digest(&criteria))
            .bind(criteria)
            .bind(&scope.revisions)
            .bind(&p.denied_anchors)
            .execute(&mut *tx)
            .await?;
        p.check()?;
        tx.commit().await?;
        Ok(id)
    }

    async fn resume(
        &self,
        db: &mut PgConnection,
        id: &str,
        approved: &ApprovedCommands,
    ) -> Result<(Scope, Question, bool)> {
        let p = self.permit;
        query("SELECT guard($1)")
            .bind(p.epoch)
            .execute(&mut *db)
            .await?;
        let (criteria, fp, closed): (Value, Vec<u8>, bool) = sqlx::query_as(
            "SELECT scope,query_sha::bytea,state='closed' FROM srch_scan
             WHERE scan=$1 AND actor=$2 AND epoch=$3 AND state IN ('active','closed') FOR UPDATE",
        )
        .bind(id)
        .bind(&p.source)
        .bind(p.epoch)
        .fetch_optional(&mut *db)
        .await?
        .context(Error::Stale)?;
        ensure!(
            digest(&criteria) == fp && criteria["rule"] == "literal/1",
            Error::Corrupt
        );
        let q: Question = serde_json::from_value(criteria["question"].clone())?;
        let scope = self.scope(db, approved, q.tag.as_ref()).await?;
        ensure!(
            criteria["scope"] == hex::encode(&scope.fingerprint),
            Error::Stale
        );
        Ok((scope, q, closed))
    }

    // Private checkpoint before acknowledgment. A crash here leaves pending
    // positions with reusable evidence. It never advances the public summary.
    pub async fn prepare(&self, db: &mut PgConnection, id: &str, limit: i32) -> Result<()> {
        ensure!((1..=128).contains(&limit), Error::Limit);
        let approved = self.authorize_search(db).await?;
        let mut tx = db.begin().await?;
        let (scope, q, closed) = self.resume(&mut tx, id, &approved).await?;
        let p = self.permit;
        if !closed {
            let rows = query(
                "SELECT t.pos,t.rev::text,t.snap::text,t.part::text,
                coalesce(p.state,s.inventory),coalesce(p.reason,s.reason)::text,
                encode(coalesce(p.proof,s.manifest),'hex')
                FROM scan_next($1,$2,$3,$4,$5::text[]::ident[]) t
                JOIN lib_snapshot s USING(snap) LEFT JOIN lib_part p USING(snap,part)
                LEFT JOIN srch_contribution c ON c.scan=t.scan AND c.pos=t.pos
                WHERE c.scan IS NULL ORDER BY t.pos",
            )
            .bind(p.epoch)
            .bind(id)
            .bind(&p.source)
            .bind(limit)
            .bind(&scope.revisions)
            .fetch_all(&mut *tx)
            .await?;
            let started = std::time::Instant::now();
            for row in rows {
                if started.elapsed().as_secs() >= 1 {
                    break;
                }
                let pos: i64 = row.try_get(0)?;
                let rev: String = row.try_get(1)?;
                let snap: String = row.try_get(2)?;
                let part: Option<String> = row.try_get(3)?;
                let state: String = row.try_get(4)?;
                let mut reason: Option<String> = row.try_get(5)?;
                let input: String = row.try_get(6)?;
                let mut result = json!({"space":scope.space,"rev":rev,"snap":snap,"part":part,
                  "state":state,"input":input,"rule":"literal/1"});
                if let Some(part) = part {
                    let mut out = projection::Projection::default();
                    ensure!(
                        out.advance(&mut tx, &scope.space, p, &snap, &part, Task::Scan(&q.term))
                            .await?,
                        Error::Incomplete
                    );
                    if out.incomplete() && reason.is_none() {
                        reason = Some("unprojected_layer".into())
                    }
                    result["matches"] = json!(out.matches());
                    result["first"] = json!(out.first());
                    result["blocks"] = json!(out.blocks);
                    result["bytes"] = json!(out.bytes);
                }
                if !p.denied_anchors.is_empty() {
                    // A whole-part hash or byte count includes excluded data.
                    for k in ["input", "bytes", "blocks"] {
                        result.as_object_mut().unwrap().remove(k);
                    }
                }
                result["reason"] = json!(reason);
                let proof = digest(&json!([id, pos, result]));
                query("INSERT INTO srch_contribution VALUES($1,$2,$3,$4)")
                    .bind(id)
                    .bind(pos)
                    .bind(result)
                    .bind(proof)
                    .execute(&mut *tx)
                    .await?;
            }
        }
        p.check()?;
        tx.commit().await?;
        Ok(())
    }

    pub async fn next(&self, db: &mut PgConnection, id: &str, limit: i32) -> Result<Value> {
        self.prepare(db, id, limit).await?;
        let approved = self.authorize_search(db).await?;
        let mut tx = db.begin().await?;
        let (_, _, closed) = self.resume(&mut tx, id, &approved).await?;
        if !closed {
            let pending: Vec<(i64, Value, Vec<u8>)> = sqlx::query_as(
                "SELECT pos,result,c.proof::bytea
                FROM srch_scan_item i JOIN srch_contribution c USING(scan,pos)
                WHERE scan=$1 AND state='pending' ORDER BY pos LIMIT $2",
            )
            .bind(id)
            .bind(limit)
            .fetch_all(&mut *tx)
            .await?;
            for (pos, result, proof) in pending {
                ensure!(digest(&json!([id, pos, result])) == proof, Error::Corrupt);
                query("SELECT accept_item($1,$2,$3,$4,$5)")
                    .bind(self.permit.epoch)
                    .bind(id)
                    .bind(&self.permit.source)
                    .bind(pos)
                    .bind(proof)
                    .execute(&mut *tx)
                    .await?;
            }
            query(
                "UPDATE srch_scan SET state='closed' WHERE scan=$1 AND NOT EXISTS
                (SELECT FROM srch_scan_item WHERE scan=$1 AND state='pending')",
            )
            .bind(id)
            .execute(&mut *tx)
            .await?;
        }
        let summary = summary(&mut tx, id).await?;
        self.permit.check()?;
        tx.commit().await?;
        self.permit.check()?;
        Ok(summary)
    }

    pub async fn report(&self, db: &mut PgConnection, id: &str, after: i64) -> Result<Value> {
        let approved = self.authorize_search(db).await?;
        let mut tx = db.begin().await?;
        self.resume(&mut tx, id, &approved).await?;
        let mut report = summary(&mut tx, id).await?;
        let rows = query(
            "SELECT pos,i.state,i.reason::text,i.rev::text,c.result,i.proof::bytea
            FROM srch_scan_item i LEFT JOIN srch_contribution c USING(scan,pos)
            WHERE i.scan=$1 AND i.pos>$2 AND i.state<>'pending' ORDER BY i.pos LIMIT 64",
        )
        .bind(id)
        .bind(after)
        .fetch_all(&mut *tx)
        .await?;
        let mut items = Vec::new();
        for row in rows {
            let pos: i64 = row.try_get(0)?;
            let result: Option<Value> = row.try_get(4)?;
            let proof: Option<Vec<u8>> = row.try_get(5)?;
            ensure!(
                result.as_ref().map(|v| digest(&json!([id, pos, v]))) == proof,
                Error::Corrupt
            );
            items.push(json!({"pos":pos,"status":row.try_get::<String,_>(1)?,
                "reason":row.try_get::<Option<String>,_>(2)?,"rev":row.try_get::<String,_>(3)?,
                "result":result,"proof":proof.map(hex::encode)}));
        }
        report["items"] = json!(items);
        self.permit.check()?;
        tx.commit().await?;
        self.permit.check()?;
        Ok(report)
    }
}

async fn summary(db: &mut PgConnection, id: &str) -> Result<Value> {
    Ok(query_scalar(include_str!("../../sql/remaining.sql"))
        .bind(id)
        .fetch_one(db)
        .await?)
}
