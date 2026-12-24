use anyhow::{Result, ensure};
use fasynthes_model::*;
use serde_json::{Value, json};
use sqlx::{
    Connection, PgConnection, Row,
    postgres::{PgConnectOptions, PgSslMode},
    query, query_scalar,
};
use std::path::Path;
mod host_refs;
pub use host_refs::*;
pub mod analysis;
pub mod blocks;
pub mod delivery;
pub mod local;
pub mod pages;
pub mod search;

pub fn version(number: i32, encoding: &str) -> Result<()> {
    ensure!(
        number / 10000 == 19 && encoding == "UTF8",
        "PostgreSQL 19 UTF8 required"
    );
    Ok(())
}
pub async fn connect(socket: &Path, database: &str, user: &str) -> Result<PgConnection> {
    ensure!(
        socket.is_absolute() && socket.join(".s.PGSQL.5432").exists(),
        "local socket required"
    );
    let opts = PgConnectOptions::new_without_pgpass()
        .socket(socket)
        .port(5432)
        .username(user)
        .database(database)
        .ssl_mode(PgSslMode::Disable)
        .options([("statement_timeout", "5000"), ("lock_timeout", "3000")]);
    let mut db = PgConnection::connect_with(&opts).await?;
    let row=query("SELECT current_setting('server_version_num')::int,current_setting('server_encoding'),inet_server_addr() IS NULL AND NOT pg_is_in_recovery()").fetch_one(&mut db).await?;
    version(row.get(0), row.get(1))?;
    ensure!(row.get::<bool, _>(2), "local primary required");
    sqlx::raw_sql("SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL READ COMMITTED; SET search_path=pg_catalog,fs,sink,pg_temp").execute(&mut db).await?;
    Ok(db)
}
pub fn profile() -> Value {
    json!({"family":"literal","targets":["E3","F3"],"context":["D3"],"mode":"DerivedGrid","training":false})
}
pub fn channel() -> Value {
    json!({"family":"simulator","model":"mock","unit":"USD-8","network":false})
}
pub async fn setup(
    db: &mut PgConnection,
    manifest: Value,
    barrier: (i64, String),
) -> Result<String> {
    ensure!(barrier == (1, "w1".into()), "Denied");
    let mut tx = db.begin().await?;
    let keep = json!({"policy":"keep","minimum_recovery":"recheck_layer"});
    let space = seed(&mut tx, manifest, keep, true).await?;
    sqlx::raw_sql("UPDATE handler SET status='enabled' WHERE status='staged';
 INSERT INTO resource_pool VALUES('lab',16777216,0);
 INSERT INTO wallet VALUES('wallet','USD-8',100,100);
 UPDATE gate SET ready=true;
 SELECT subscribe(1,c,2,ARRAY['revision.revoked','quality.changed','head.promoted','run.updated']) FROM (VALUES('X'),('Y')) t(c)").execute(&mut *tx).await?;
    tx.commit().await?;
    Ok(space)
}
pub async fn ready(db: &mut PgConnection, barrier: (i64, String), spec: &Value) -> Result<()> {
    let ok:bool=query_scalar("SELECT EXISTS(SELECT FROM gate WHERE ready AND epoch=$1 AND watermark=$2) AND EXISTS(SELECT FROM handler WHERE spec=$3 AND manifest=$4 AND status='enabled' AND kind='reader')").bind(barrier.0).bind(barrier.1).bind(digest(spec)).bind(spec).fetch_one(db).await?;
    ensure!(ok, "Denied");
    Ok(())
}
pub mod billing;

async fn seed(db: &mut PgConnection, manifest: Value, keep: Value, lab: bool) -> Result<String> {
    query("INSERT INTO policy_version VALUES($1,$1,NULL,$2,'init')")
        .bind(digest(&keep))
        .bind(keep.clone())
        .execute(&mut *db)
        .await?;
    let space:String=query_scalar("INSERT INTO gate(space,epoch,ready,watermark,policy_sha) VALUES(uuidv7(),1,false,'w1',$1) RETURNING space::text").bind(digest(&keep)).fetch_one(&mut *db).await?;
    let reader = if lab && manifest["trial"] == true {
        "pdf"
    } else {
        "office"
    };
    let mut handlers = vec![(reader, "reader", manifest)];
    if lab {
        handlers.extend([
            ("literal", "profile", profile()),
            ("simulator", "executor", channel()),
        ]);
    }
    for (family, kind, m) in handlers {
        query("INSERT INTO handler VALUES($1,$2,'1',$3,$4,'staged')")
            .bind(digest(&m))
            .bind(family)
            .bind(kind)
            .bind(m)
            .execute(&mut *db)
            .await?;
    }

    Ok(space)
}

pub async fn initialize(
    db: &mut PgConnection,
    manifest: Value,
    config: &Value,
    sources: &[String],
) -> Result<String> {
    let mut tx = db.begin().await?;
    query("SELECT pg_advisory_xact_lock(192003)")
        .execute(&mut *tx)
        .await?;
    if let Some(space) = query_scalar("SELECT space::text FROM gate WHERE policy_sha=$1")
        .bind(digest(config))
        .fetch_optional(&mut *tx)
        .await?
    {
        tx.commit().await?;
        return Ok(space);
    }
    let space = seed(&mut tx, manifest, config.clone(), false).await?;
    for source in sources {
        query("INSERT INTO resource_pool VALUES($1,16777216,0)")
            .bind(source)
            .execute(&mut *tx)
            .await?;
    }
    sqlx::raw_sql(
        "UPDATE handler SET status='enabled' WHERE status='staged'; UPDATE gate SET ready=true",
    )
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(space)
}
pub mod installation;
