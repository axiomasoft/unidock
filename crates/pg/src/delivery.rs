use super::*;
use fasynthes_core::PolicyGate;
pub async fn events(db: &mut PgConnection, consumer: &str, resync: bool) -> Result<Vec<String>> {
    let sql = if resync {
        "SELECT eid::text FROM resync((SELECT epoch FROM gate),$1,NULL,1000)"
    } else {
        "SELECT eid::text FROM delivery WHERE consumer=$1 AND ack IS NULL AND due<=clock_timestamp() ORDER BY eid LIMIT 1000"
    };
    Ok(query_scalar(sql).bind(consumer).fetch_all(db).await?)
}
pub async fn apply(
    db: &mut PgConnection,
    sink: &mut PgConnection,
    consumer: &str,
    eid: &str,
    policy: &impl PolicyGate,
    lose_ack: bool,
) -> Result<String> {
    let mut tx = db.begin().await?;
    query("SELECT guard(epoch) FROM gate")
        .execute(&mut *tx)
        .await?;
    let e=query("SELECT g.space::text,e.kind,e.epoch,e.proof::bytea,e.rev::text,e.snap::text,d.ack::bytea,
 r.doc::text,e.head_generation,h.snap=e.snap AND path_ok(e.rev) AND readable(e.snap)
 AND NOT EXISTS(SELECT FROM revision later WHERE later.doc=r.doc AND later.version_no>r.version_no),
 jsonb_build_object('v',1,'delivery_key',a.delivery_key,'external',jsonb_build_object('kind',x.kind,'object_key',x.object_key,'version_key',x.version_key,'occurrence',x.occurrence),
 'origin',x.origin,'version_no',r.version_no,'bytes',b.bytes,'sha',encode(b.sha,'hex'),'acl',r.acl),g.epoch,e.run::text
 FROM event e JOIN delivery d USING(eid) JOIN subscriber sub USING(consumer) JOIN revision r USING(rev)
 JOIN blob b ON b.sha=r.sha JOIN host_refs x ON x.rev=r.rev JOIN acquisition a ON a.rev=r.rev AND a.source=x.source
 LEFT JOIN head h ON h.rev=r.rev CROSS JOIN gate g
 WHERE sub.active AND sub.wire_version=2 AND e.kind=ANY(sub.event_kinds) AND d.consumer=$1 AND e.eid=$2 AND x.source='lab'
 ORDER BY a.delivery_key LIMIT 1").bind(consumer).bind(eid).fetch_one(&mut *tx).await?;
    let space: String = e.get(0);
    let kind: &str = e.get(1);
    let doc: String = e.get(7);
    let prior: Option<Vec<u8>> = e.get(6);
    let c: HostCommand = serde_json::from_value(e.get(10))?;
    let permit = policy.require(&c, "can_apply");
    let current = e.get::<Option<bool>, _>(9) == Some(true);
    let allowed = permit
        .as_ref()
        .is_ok_and(|p| p.epoch == e.get::<i64, _>(11) && p.check().is_ok());
    let event = json!({"v":2,"space":space,"eid":eid,"kind":kind,"epoch":e.get::<i64,_>(2),
 "proof":hash(json!([eid,consumer,e.get::<Vec<u8>,_>(3)]).to_string())});
    ensure!(
        jsonschema::is_valid(
            &serde_json::from_str(include_str!("../../../schemas/v2/event.json"))?,
            &event
        ),
        "event schema"
    );
    let event_sha = digest(&event);
    let (status, key, result, generation) = match kind {
        "head.promoted" if allowed && current => (
            "applied",
            format!("head-{doc}"),
            e.get::<String, _>(5),
            e.get::<i64, _>(8),
        ),
        "run.updated" if allowed && current => {
            let run: String = e.get(12);
            let state: String = query_scalar("SELECT state FROM run WHERE run=$1")
                .bind(&run)
                .fetch_one(&mut *tx)
                .await?;
            ("applied", format!("run-{run}"), state, 1)
        }
        "revision.revoked" | "quality.changed" => {
            ("applied", format!("invalidate-{eid}"), kind.into(), 1)
        }
        "head.promoted" | "run.updated" => (
            if allowed { "stale" } else { "denied" },
            doc,
            String::new(),
            1,
        ),
        _ => anyhow::bail!("event kind"),
    };
    let mut recipient = sink.begin().await?;
    query("SELECT pg_advisory_xact_lock(hashtextextended($1,0))")
        .bind(format!("{space}/{consumer}/{key}"))
        .execute(&mut *recipient)
        .await?;
    let outcome: String = query_scalar("SELECT sink.apply($1::text::uuid,$2,$3,$4,$5,$6,$7,$8)")
        .bind(&space)
        .bind(consumer)
        .bind(eid)
        .bind(&event_sha)
        .bind(status)
        .bind(key)
        .bind(result)
        .bind(generation)
        .fetch_one(&mut *recipient)
        .await?;
    let confirmation = json!({"v":1,"space":space,"eid":eid,"consumer":consumer,"outcome":outcome,"proof":hex::encode(event_sha)});
    ensure!(
        jsonschema::is_valid(
            &serde_json::from_str(include_str!("../../../schemas/v1/ack.json"))?,
            &confirmation
        ),
        "ACK schema"
    );
    let ack = digest(&confirmation);
    if let Some(old) = &prior {
        ensure!(*old == ack, "reconcile ACK");
    }
    if status == "applied" && matches!(kind, "head.promoted" | "run.updated") {
        permit?.check()?;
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
    Ok(outcome)
}
