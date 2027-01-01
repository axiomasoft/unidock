//! Operator-selected rebuilds. The preview binds the source, authority epoch,
//! selected immutable snapshots, and target reader. Never hold a PostgreSQL
//! writer lock across a policy call.
use crate::*;
use unidock_core::{Permit, PolicyGate};

struct Selection<'a> {
    state: &'a str,
    field: &'a str,
    value: &'a str,
    limit: i64,
    ticket: Option<Vec<u8>>,
}

impl<'a> Selection<'a> {
    fn parse(args: &'a [String]) -> Result<Self> {
        let [state, field, value, limit, tail @ ..] = args else {
            anyhow::bail!(Error::BadSchema)
        };
        let limit = limit.parse::<i64>().map_err(|_| Error::BadSchema)?;
        ensure!(
            matches!(state.as_str(), "failed" | "sealed")
                && matches!(field.as_str(), "rev" | "reason" | "reader" | "doc")
                && id(value)
                && (1..=100).contains(&limit),
            Error::BadSchema
        );
        let ticket = match tail {
            [] => None,
            [flag, token] if flag == "--apply" && token.len() == 64 => {
                Some(hex::decode(token).map_err(|_| Error::BadSchema)?)
            }
            _ => anyhow::bail!(Error::BadSchema),
        };
        Ok(Self {
            state,
            field,
            value,
            limit,
            ticket,
        })
    }

    async fn candidates(&self, db: &mut PgConnection, source: &str) -> Result<Vec<Value>> {
        Ok(query_scalar(include_str!("../sql/rebuild_candidates.sql"))
            .bind(source)
            .bind(self.state)
            .bind(self.field)
            .bind(self.value)
            .bind(self.limit)
            .fetch_all(db)
            .await?)
    }
}

async fn authorize(
    db: &mut PgConnection,
    policy: &dyn PolicyGate,
    gate: &Permit,
    rev: &str,
) -> Result<Permit> {
    let (source, c, r) = binding(db, rev).await?;
    let p = policy.require(&c, "build")?;
    ensure!(
        source == gate.source
            && p.source == source
            && p.epoch == gate.epoch
            && p.watermark == gate.watermark
            && p.denied_anchors.is_empty()
            && resolve(db, &c, rev, &p).await? == r.doc,
        Error::Denied
    );
    Ok(p)
}

pub async fn command(
    db: &mut PgConnection,
    policy: &dyn PolicyGate,
    spec: &Value,
    args: &[String],
) -> Result<Value> {
    let gate = policy.library()?;
    ensure!(gate.denied_anchors.is_empty(), Error::Denied);
    ready(db, (gate.epoch, gate.watermark.clone()), spec).await?;
    if let [op, new, old] = args
        && op == "rollback"
    {
        return rollback(db, policy, &gate, new, old).await;
    }
    let selection = Selection::parse(args)?;
    let selection_sha = digest(&json!([gate.source, &args[..4], spec]));
    if let Some(ticket) = &selection.ticket {
        let revisions: Vec<String> = query_scalar(
            "SELECT rev::text FROM wrk_rebuild WHERE ticket=$1 AND selection_sha=$2 ORDER BY rev",
        )
        .bind(ticket)
        .bind(&selection_sha)
        .fetch_all(&mut *db)
        .await?;
        if !revisions.is_empty() {
            for rev in &revisions {
                authorize(db, policy, &gate, rev).await?.check()?;
            }
            gate.check()?;
            return Ok(json!({"queued":revisions.len(),"replay":true}));
        }
    }
    let items = selection.candidates(db, &gate.source).await?;
    let mut permits = Vec::new();
    for item in &items {
        permits.push(
            authorize(
                db,
                policy,
                &gate,
                item["rev"].as_str().ok_or(Error::Corrupt)?,
            )
            .await?,
        );
    }
    let ticket = digest(&json!([selection_sha, gate.epoch, gate.watermark, items]));
    let Some(expected) = &selection.ticket else {
        gate.check()?;
        return Ok(
            json!({"items":items, "target_reader":hex::encode(digest(spec)), "ticket":hex::encode(ticket)}),
        );
    };
    ensure!(expected == &ticket && !items.is_empty(), Error::Stale);
    let mut tx = db.begin().await?;
    gate::lock_global_exclusive(&mut tx).await?;
    ensure!(
        selection.candidates(&mut tx, &gate.source).await? == items,
        Error::Stale
    );
    for (item, p) in items.iter().zip(&permits) {
        p.check()?;
        query("SELECT fs.request_rebuild($1,$2,$3,$4,$5)")
            .bind(gate.epoch)
            .bind(item["snap"].as_str().ok_or(Error::Corrupt)?)
            .bind(digest(spec))
            .bind(&ticket)
            .bind(&selection_sha)
            .execute(&mut *tx)
            .await?;
    }
    for p in permits {
        p.check()?;
    }
    gate.check()?;
    tx.commit().await?;
    Ok(json!({"queued":items.len(),"replay":false}))
}

async fn rollback(
    db: &mut PgConnection,
    policy: &dyn PolicyGate,
    gate: &Permit,
    new: &str,
    old: &str,
) -> Result<Value> {
    ensure!(id(new) && id(old) && new != old, Error::BadSchema);
    let rev: String =
        query_scalar("SELECT rev::text FROM wrk_rebuild WHERE snap=$1 AND previous=$2")
            .bind(new)
            .bind(old)
            .fetch_optional(&mut *db)
            .await?
            .ok_or(Error::Denied)?;
    let p = authorize(db, policy, gate, &rev).await?;
    let mut tx = db.begin().await?;
    gate::lock_global_exclusive(&mut tx).await?;
    let allowed: bool = query_scalar(
        "SELECT EXISTS(SELECT FROM lib_snapshot s JOIN lib_head h USING(rev)
        WHERE s.snap=$1 AND s.state='superseded' AND s.superseded_by=$2 AND h.snap=$2
        AND readable(s.snap) AND path_ok(s.rev)
        AND NOT EXISTS (SELECT FROM lib_snapshot b WHERE b.rev=s.rev AND b.state='building'))",
    )
    .bind(old)
    .bind(new)
    .fetch_one(&mut *tx)
    .await?;
    ensure!(allowed, Error::Stale);
    query("SELECT promote($1,$2,$3,$4)")
        .bind(p.epoch)
        .bind(&rev)
        .bind(old)
        .bind(new)
        .execute(&mut *tx)
        .await?;
    query(
        "INSERT INTO lib_audit(actor,action,object_id,decision,epoch,proof)
        VALUES(current_user,'rebuild_rollback',$1,'restored',$2,$3)",
    )
    .bind(old)
    .bind(p.epoch)
    .bind(digest(&json!([rev, new, old])))
    .execute(&mut *tx)
    .await?;
    p.check()?;
    gate.check()?;
    tx.commit().await?;
    Ok(json!({"head":old}))
}
