use crate::*;
use anyhow::Context;
use sqlx::postgres::PgRow;
use unidock_core::{Catalog, Permit};
use unidock_model::Error;
#[derive(Clone, Copy, PartialEq, Default)]
pub enum Cut {
    #[default]
    None,
    BeforeCommit,
    AfterCommit,
}
pub struct Ingress {
    pub coordinator: PgConnection,
    pub ingress: PgConnection,
    pub cut: Cut,
    pub source: String,
}
fn receipt(source: &str, row: PgRow, c: &HostCommand) -> Result<Accepted> {
    let fp: Vec<u8> = row.try_get(2)?;
    ensure!(fp == c.fingerprint_for(source), Error::Conflict);
    Ok(Accepted {
        doc: row.try_get(0)?,
        rev: row.try_get(1)?,
        request_sha: hex::encode(fp),
        replica_alive: row.try_get(3)?,
    })
}
fn classify(e: sqlx::Error) -> anyhow::Error {
    if let Some(db) = e.as_database_error() {
        let msg = db.message();
        if msg.contains("conflict") {
            return anyhow::anyhow!(Error::Conflict);
        }
        if matches!(msg, "denied" | "stale policy") {
            return anyhow::anyhow!(Error::Denied);
        }
        if msg == "quota" {
            return anyhow::anyhow!(Error::CapacityExhausted);
        }
    }
    e.into()
}
impl unidock_core::HostReader for Ingress {
    async fn read_binding(&mut self, r: &ReadReceipt) -> Result<HostCommand> {
        let (_, command, _) =
            lookup(&mut self.coordinator, &r.rev, Some((&self.source, r))).await?;
        Ok(command)
    }
    async fn host_read(
        &mut self,
        p: &Permit,
        c: &HostCommand,
        request: &HostRead,
    ) -> Result<Value> {
        ensure!(p.source == self.source, Error::Denied);
        crate::host_read::read(&mut self.coordinator, p, c, request, false).await
    }
    async fn host_read_with_summary(
        &mut self,
        p: &Permit,
        c: &HostCommand,
        request: &HostRead,
    ) -> Result<Value> {
        ensure!(p.source == self.source, Error::Denied);
        crate::host_read::read(&mut self.coordinator, p, c, request, true).await
    }
}
impl Catalog for Ingress {
    async fn release_staged(&mut self, token: &str) -> Result<()> {
        query("SELECT release_resource($1,$2)")
            .bind(token)
            .bind(sha(format!("rejected:{token}")))
            .execute(&mut self.coordinator)
            .await?;
        Ok(())
    }
    async fn replay(&mut self, receipt: &Accepted) -> Result<()> {
        query("INSERT INTO lib_audit(actor,action,object_id,decision,epoch) SELECT $1,'replay',$2,'accepted',epoch FROM lib_gate")
            .bind(&self.source).bind(&receipt.rev).execute(&mut self.coordinator).await?;
        Ok(())
    }
    async fn allocate(&mut self, c: &HostCommand) -> Result<String> {
        let token: String = query_scalar("SELECT uuidv7()::text")
            .fetch_one(&mut self.coordinator)
            .await?;
        query("SELECT allocate($4,$1,$2,$3)")
            .bind(&token)
            .bind(&c.delivery_key)
            .bind(c.bytes.max(1) as i64)
            .bind(&self.source)
            .execute(&mut self.coordinator)
            .await
            .map_err(classify)?;
        Ok(token)
    }
    async fn receive_bound(&mut self, p: Permit, c: &HostCommand, token: &str) -> Result<Accepted> {
        ensure!(p.source == self.source, Error::Denied);
        p.check()?;
        let x = &c.external;
        let mut tx = self.ingress.begin().await?;
        let row = query(include_str!("../../sql/receive.sql"))
            .bind(p.epoch)
            .bind(&c.delivery_key)
            .bind(c.fingerprint_for(&self.source))
            .bind(&x.kind)
            .bind(&x.object_key)
            .bind(&x.occurrence)
            .bind(&x.version_key)
            .bind(c.version_no)
            .bind(json!(c.origin))
            .bind(&c.acl)
            .bind(hex::decode(&c.sha)?)
            .bind(c.bytes as i64)
            .bind(token)
            .bind(&self.source)
            .fetch_one(&mut *tx)
            .await
            .map_err(classify)?;
        let answer = receipt(&self.source, row, c)?;
        if self.cut == Cut::BeforeCommit {
            tx.rollback().await?;
            anyhow::bail!(Error::UnknownCommit)
        }
        p.check()?;
        tx.commit()
            .await
            .map_err(|_| anyhow::anyhow!(Error::UnknownCommit))?;
        ensure!(self.cut != Cut::AfterCommit, Error::UnknownCommit);
        p.check()?;
        Ok(answer)
    }
    async fn status(&mut self, p: Permit, c: &HostCommand) -> Result<Option<Accepted>> {
        ensure!(p.source == self.source, Error::Denied);
        p.check()?;
        let row = query("SELECT doc::text,rev::text,request_sha::bytea,replica_alive FROM host_status($1,$2,$3,$4)")
            .bind(p.epoch)
            .bind(&self.source)
            .bind(&c.delivery_key)
            .bind(c.fingerprint_for(&self.source))
            .fetch_optional(&mut self.ingress)
            .await
            .map_err(classify)?;
        p.check()?;
        row.map(|r| receipt(&self.source, r, c)).transpose()
    }
}
pub async fn resolve(
    db: &mut PgConnection,
    c: &HostCommand,
    rev: &str,
    p: &Permit,
) -> Result<String> {
    p.check()?;
    let x = &c.external;
    let row = query(include_str!("../../sql/resolve.sql"))
        .bind(p.epoch)
        .bind(&p.watermark)
        .bind(&x.kind)
        .bind(&x.object_key)
        .bind(&x.occurrence)
        .bind(&x.version_key)
        .bind(&p.source)
        .fetch_one(&mut *db)
        .await?;
    ensure!(
        row.get::<String, _>(1) == rev
            && row.get::<Value, _>(2) == json!(c.origin)
            && hex::encode(row.get::<Vec<u8>, _>(3)) == c.sha
            && row.get::<i64, _>(4) == c.bytes as i64
            && row.get::<String, _>(5) == c.acl
            && row.get::<i64, _>(6) == c.version_no,
        Error::Denied
    );
    let reverse: Value = query_scalar(
        "SELECT jsonb_build_array(kind,object_key,occurrence,version_key,origin)
 FROM host_refs WHERE rev=$1 AND source=$2",
    )
    .bind(rev)
    .bind(&p.source)
    .fetch_one(db)
    .await?;
    ensure!(
        reverse == json!([x.kind, x.object_key, x.occurrence, x.version_key, c.origin]),
        Error::Denied
    );
    p.check()?;
    Ok(row.try_get(0)?)
}

pub async fn binding(db: &mut PgConnection, rev: &str) -> Result<(String, HostCommand, Accepted)> {
    lookup(db, rev, None).await
}
async fn lookup(
    db: &mut PgConnection,
    rev: &str,
    key: Option<(&str, &ReadReceipt)>,
) -> Result<(String, HostCommand, Accepted)> {
    let row = query(include_str!("../../sql/binding.sql"))
        .bind(rev)
        .bind(key.map(|(source, _)| source))
        .bind(key.map(|(_, r)| &r.doc))
        .bind(key.map(|(_, r)| hex::decode(&r.request_sha)).transpose()?)
        .fetch_optional(db)
        .await?
        .context(Error::Denied)?;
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
        Error::Conflict
    );
    Ok((source, command, receipt))
}
