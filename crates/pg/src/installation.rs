use super::*;
use anyhow::Context;

pub async fn migrations(db: &mut PgConnection) -> Result<()> {
    let history: Vec<(i32, String)> =
        sqlx::query_as("SELECT version,sha FROM install.history ORDER BY version")
            .fetch_all(db)
            .await?;
    let scripts = [
        include_str!("../../../migrations/pg19/001_library.sql"),
        include_str!("../../../migrations/pg19/002_work.sql"),
        include_str!("../../../migrations/pg19/003_library_tx.sql"),
        include_str!("../../../migrations/pg19/004_analysis_tx.sql"),
        include_str!("../../../migrations/pg19/005_operations.sql"),
        include_str!("../../../migrations/pg19/006_policy.sql"),
        include_str!("../../../migrations/pg19/007_host_refs.sql"),
        include_str!("../../../migrations/pg19/008_search.sql"),
    ];
    ensure!(
        history.len() == scripts.len()
            && scripts
                .iter()
                .enumerate()
                .all(|(i, s)| history[i] == (i as i32 + 1, hash(s))),
        "migration mismatch"
    );
    Ok(())
}

// The acquisition itself is the durable queue entry, including after a lost COMMIT reply.
pub async fn next(db: &mut PgConnection) -> Result<Option<String>> {
    Ok(query_scalar(
        "SELECT rev::text FROM acquisition a WHERE path_ok(rev) AND EXISTS(SELECT FROM revision r JOIN replica u USING(sha) WHERE r.rev=a.rev AND u.state='held') AND NOT EXISTS
    (SELECT FROM snapshot s WHERE s.rev=a.rev AND s.state<>'building') ORDER BY received_at LIMIT 1",
    )
    .fetch_optional(db)
    .await?)
}

pub async fn binding(db: &mut PgConnection, rev: &str) -> Result<(String, HostCommand, Accepted)> {
    let row=query("SELECT x.source::text,x.doc::text,encode(a.request_sha,'hex'),
    jsonb_build_object('v',1,'delivery_key',a.delivery_key,'external',jsonb_build_object(
    'kind',x.kind,'object_key',x.object_key,'version_key',x.version_key,'occurrence',x.occurrence),
    'origin',x.origin,'version_no',r.version_no,'bytes',b.bytes,'sha',encode(b.sha,'hex'),'acl',r.acl)
    FROM host_refs x JOIN revision r USING(rev,doc) JOIN blob b USING(sha)
    JOIN acquisition a ON a.rev=x.rev AND a.source=x.source
    WHERE x.rev=$1 AND path_ok(x.rev) ORDER BY a.received_at LIMIT 1")
    .bind(rev).fetch_optional(db).await?.context("Denied")?;
    let source: String = row.get(0);
    let command: HostCommand = serde_json::from_value(row.get(3))?;
    command.validate()?;
    let receipt = Accepted {
        doc: row.get(1),
        rev: rev.into(),
        request_sha: row.get(2),
        replica_alive: true,
    };
    ensure!(
        receipt.request_sha == hex::encode(command.fingerprint_for(&source)),
        "Conflict"
    );
    Ok((source, command, receipt))
}

// The exclusive writer holds /journal. The previous child has exited or lost
// its pipe, and never had database credentials. Reclaim only its read leases.
pub async fn recover(db: &mut PgConnection) -> Result<()> {
    query(
        "UPDATE job j SET state='ready',worker=NULL,expires=NULL FROM snapshot s
       WHERE j.snap=s.snap AND s.state='building' AND j.stage='read' AND j.state='leased'",
    )
    .execute(db)
    .await?;
    Ok(())
}
pub async fn interrupted(db: &mut PgConnection, rev: &str, reason: &str) -> Result<()> {
    query("WITH closed AS (
       UPDATE snapshot SET state='failed',reason=$2 WHERE rev=$1 AND state='building' RETURNING snap)
       UPDATE job SET state='failed',reason=$2,worker=NULL,expires=NULL
       WHERE snap IN (SELECT snap FROM closed) AND stage='read' AND state IN ('ready','leased')")
        .bind(rev).bind(reason).execute(db).await?;
    Ok(())
}

pub async fn revoke_ancestor(db: &mut PgConnection, source: &str) -> Result<()> {
    let mut tx = db.begin().await?;
    let epoch: i64 = query_scalar("SELECT epoch FROM gate FOR UPDATE")
        .fetch_one(&mut *tx)
        .await?;
    if epoch == 1 {
        let revs: Vec<String> = query_scalar(
            "SELECT rev::text FROM host_refs WHERE source=$1
            AND origin @> '[{\"kind\":\"document\",\"id\":\"17\",\"version\":\"51\"}]'",
        )
        .bind(source)
        .fetch_all(&mut *tx)
        .await?;
        let proof = sha("document/17/51");
        for rev in revs {
            query("UPDATE revision SET revoked=true WHERE rev=$1")
                .bind(&rev)
                .execute(&mut *tx)
                .await?;
            query("INSERT INTO event(eid,rev,kind,epoch,proof) VALUES(uuidv7()::text,$1,'revision.revoked',2,$2)").bind(&rev).bind(&proof).execute(&mut *tx).await?;
            query("INSERT INTO audit(actor,action,object_id,decision,epoch,proof) VALUES('policy','revoke',$1,'closed',2,$2)").bind(&rev).bind(&proof).execute(&mut *tx).await?;
        }
        query("UPDATE gate SET epoch=2,watermark='w2',catalog_epoch=catalog_epoch+1")
            .execute(&mut *tx)
            .await?;
    }
    tx.commit().await?;
    Ok(())
}
