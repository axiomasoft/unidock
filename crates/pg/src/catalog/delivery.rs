use crate::*;
use std::sync::OnceLock;
use unidock_core::PolicyGate;
use unidock_model::Error;

fn event_validator() -> &'static jsonschema::Validator {
    static V: OnceLock<jsonschema::Validator> = OnceLock::new();
    V.get_or_init(|| {
        jsonschema::validator_for(
            &serde_json::from_str(include_str!("../../../../schemas/v1/event.json"))
                .expect("event schema"),
        )
        .expect("event validator")
    })
}

fn ack_validator() -> &'static jsonschema::Validator {
    static V: OnceLock<jsonschema::Validator> = OnceLock::new();
    V.get_or_init(|| {
        jsonschema::validator_for(
            &serde_json::from_str(include_str!("../../../../schemas/v1/ack.json"))
                .expect("ack schema"),
        )
        .expect("ack validator")
    })
}
pub async fn events(db: &mut PgConnection, consumer: &str, resync: bool) -> Result<Vec<String>> {
    if !resync {
        return Ok(query_scalar("SELECT eid::text FROM wrk_delivery WHERE consumer=$1 AND ack IS NULL AND due<=clock_timestamp() ORDER BY eid LIMIT 1000").bind(consumer).fetch_all(db).await?);
    }
    let mut ids = Vec::new();
    loop {
        let page: Vec<String> = query_scalar(
            "SELECT eid::text FROM resync((SELECT epoch FROM lib_gate),$1,$2,1000) ORDER BY eid",
        )
        .bind(consumer)
        .bind(ids.last())
        .fetch_all(&mut *db)
        .await?;
        let done = page.len() < 1000;
        ids.extend(page);
        if done {
            return Ok(ids);
        }
    }
}
pub async fn apply(
    db: &mut PgConnection,
    sink: &mut PgConnection,
    consumer: &str,
    eid: &str,
    policy: &impl PolicyGate,
    lose_ack: bool,
) -> Result<String> {
    // Acquire the policy section before taking a SQL lock. Re-read state under guard.
    let scope = policy.library()?;
    let sql = include_str!("../../sql/application.sql");
    let before = query(sql)
        .bind(consumer)
        .bind(eid)
        .fetch_one(&mut *db)
        .await?;
    ensure!(
        scope.source == before.get::<String, _>("source"),
        Error::Denied
    );
    let projection = query(include_str!("../../sql/confirmed-projection.sql"))
        .bind(eid)
        .fetch_optional(&mut *db)
        .await?;
    let applicable = projection.is_some()
        || matches!(
            before.get::<&str, _>("kind"),
            "head.promoted" | "run.updated"
        );
    let permit = if applicable && before.get::<Option<bool>, _>("can_apply") == Some(true) {
        let (_, c, _) = binding(db, before.get("rev")).await?;
        Some(policy.require(&c, "can_apply")?)
    } else {
        None
    };
    let mut tx = db.begin().await?;
    query("SELECT guard($1)")
        .bind(scope.epoch)
        .execute(&mut *tx)
        .await?;
    let e = query(sql)
        .bind(consumer)
        .bind(eid)
        .fetch_one(&mut *tx)
        .await?;
    scope.check()?;
    ensure!(
        scope.watermark == e.get::<String, _>("watermark"),
        Error::Denied
    );
    let space: String = e.get("space");
    let incarnation_id: String = e.get("incarnation_id");
    let kind: &str = e.get("kind");
    let doc: String = e.get("doc");
    let prior: Option<Vec<u8>> = e.get("ack");
    let current = e.get::<Option<bool>, _>("can_apply") == Some(true);
    if current && applicable {
        ensure!(
            permit.as_ref().is_some_and(|p| p.source == scope.source
                && p.epoch == scope.epoch
                && p.watermark == scope.watermark
                && p.denied_anchors.is_empty()
                && p.check().is_ok()),
            Error::Denied
        );
    }
    let event = json!({"v":1,"space":space,"incarnation_id":incarnation_id,"eid":eid,"kind":kind,"epoch":e.get::<i64,_>("epoch"),
 "proof":hash(json!([eid,consumer,e.get::<Vec<u8>,_>("proof")]).to_string())});
    ensure!(event_validator().is_valid(&event), "event schema");
    let event_sha = digest(&event);
    let (status, key, result, generation) = match kind {
        "head.promoted" if current => (
            "applied",
            format!("head-{doc}"),
            e.get::<String, _>("snap"),
            e.get::<i64, _>("head_generation"),
        ),
        "run.updated" if current => {
            let run: String = e.get("run");
            let state: String = query_scalar("SELECT state FROM wrk_run WHERE run=$1")
                .bind(&run)
                .fetch_one(&mut *tx)
                .await?;
            ("applied", format!("run-{run}"), state, 1)
        }
        "revision.revoked" | "quality.changed" => {
            ("applied", format!("invalidate-{eid}"), kind.into(), 1)
        }
        "head.promoted" | "run.updated" => ("stale", doc, String::new(), 1),
        _ => anyhow::bail!("event kind"),
    };
    let mut recipient = sink.begin().await?;
    query("SELECT pg_advisory_xact_lock(hashtextextended($1,0))")
        .bind(format!("{space}/{consumer}/{key}"))
        .execute(&mut *recipient)
        .await?;
    // A historical ACK is evidence of an earlier outcome, never a new grant.
    let confirmation = |outcome: &str| json!({"v":1,"space":space,"eid":eid,"consumer":consumer,"outcome":outcome,"proof":hex::encode(&event_sha)});
    if let Some(old) = &prior {
        ensure!(
            ["applied", "stale", "denied"]
                .iter()
                .any(|o| digest(&confirmation(o)) == *old),
            "reconcile ACK"
        );
        ensure!(
            status != "applied" || digest(&confirmation(status)) == *old,
            "reconcile ACK"
        );
    }
    let outcome: String =
        query_scalar("SELECT sink.apply($1::text::uuid,$2,$3,$4,$5,$6,$7,$8,$9::text::uuid)")
            .bind(&space)
            .bind(consumer)
            .bind(eid)
            .bind(&event_sha)
            .bind(status)
            .bind(key)
            .bind(result)
            .bind(generation)
            .bind(&incarnation_id)
            .fetch_one(&mut *recipient)
            .await?;
    if let Some(old) = projection
        && current
    {
        let live = query(include_str!("../../sql/confirmed-projection.sql"))
            .bind(eid)
            .fetch_one(&mut *tx)
            .await?;
        ensure!(
            live.get::<&str, _>("digest") == old.get::<&str, _>("digest"),
            Error::Conflict
        );
        query(include_str!("../../../../migrations/consumer/revise.sql"))
            .bind(&space)
            .bind(consumer)
            .bind(eid)
            .bind(live.get::<&str, _>("command"))
            .bind(live.get::<&str, _>("digest"))
            .bind(live.get::<&str, _>("run"))
            .bind(live.get::<&str, _>("output"))
            .execute(&mut *recipient)
            .await?;
    }
    let confirmation = confirmation(&outcome);
    ensure!(ack_validator().is_valid(&confirmation), "ACK schema");
    let ack = digest(&confirmation);

    if current && applicable {
        permit
            .as_ref()
            .ok_or_else(|| anyhow::anyhow!(Error::Denied))?
            .check()?;
    }
    recipient.commit().await?;
    if !lose_ack && prior.is_none() {
        query("SELECT acknowledge($1,$2,$3)")
            .bind(consumer)
            .bind(eid)
            .bind(ack)
            .execute(&mut *tx)
            .await?;
    }
    tx.commit().await?;
    Ok(if status == "stale" {
        status.into()
    } else {
        outcome
    })
}
