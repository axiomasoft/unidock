use anyhow::{Result, ensure};
use fasynthes_io::{policy_client::Policy, record};
use fasynthes_model::hash;
use fasynthes_pg::analysis::Task;
use serde_json::{Value, json};
use sqlx::{PgConnection, Row};
use std::path::PathBuf;
pub struct Simulator {
    pub steps: PathBuf,
    pub executor: PathBuf,
}
impl Simulator {
    // After a restart use only durable keys. No Task, body or original is required.
    pub async fn reconcile(&self, db: &mut PgConnection) -> Result<(usize, usize)> {
        let rows=sqlx::query("SELECT a.id::text, a.send_key::text, encode(a.bundle,'hex'), encode(a.channel,'hex'), o.facts->>'grant_sha'
            FROM wrk_attempt a JOIN wrk_observation o ON a.id=o.attempt
            WHERE o.kind='call.armed' AND a.connection='offline' AND a.transport IN ('armed','unknown','accepted')").fetch_all(db).await?;
        let mut calls = 0;
        for row in &rows {
            let attempt: &str = row.try_get(0)?;
            let key: &str = row.try_get(1)?;
            let bundle: &str = row.try_get(2)?;
            let channel: &str = row.try_get(3)?;
            let grant: &str = row.try_get(4)?;
            ensure!(fasynthes_model::id(key), "invalid send key");
            let log: Value = serde_json::from_slice(&std::fs::read(self.steps.join(key))?)?;
            ensure!(
                log == json!({"grant":grant,"step":"call.armed","send_key":key,"attempt":attempt,"bundle":bundle}),
                "journal mismatch"
            );
            let path = self.executor.join(key);
            if path.try_exists()? {
                let stored: Value = serde_json::from_slice(&std::fs::read(path)?)?;
                ensure!(
                    stored
                        == json!({"send_key":key,"channel":channel,"bundle":bundle,"attempt":attempt,"model":"mock","cost":1}),
                    "inspection mismatch"
                );
                calls += 1;
            }
        }
        Ok((rows.len(), calls))
    }
    fn receipt(t: &Task) -> Value {
        json!({"send_key":t.run,"channel":hash(fasynthes_pg::channel().to_string()),"bundle":hex::encode(t.bundle()),"attempt":t.attempt(),"model":"mock","cost":1})
    }
    pub fn invoice(&self, t: &Task) -> Result<Value> {
        ensure!(self.inspect(t)?, "no invoice");
        Ok(Self::receipt(t))
    }
    pub async fn dispatch(
        &self,
        db: &mut PgConnection,
        policy: &Policy,
        t: &Task,
        stop_before: bool,
    ) -> Result<Option<Value>> {
        let permit = t.call_step(db, policy).await?;
        let log = json!({"grant":permit.proof,"step":"call.armed","send_key":t.run,"attempt":t.attempt(),"bundle":hex::encode(t.bundle())});
        record(&self.steps.join(&t.run), log.to_string().as_bytes())?;
        if stop_before {
            return Ok(None);
        }
        permit.check()?;
        // Independent create_new counter. A replay fails even after the coordinator exits.
        record(
            &self.executor.join(&t.run),
            Self::receipt(t).to_string().as_bytes(),
        )?;
        Ok(Some(t.literal()))
    }
    pub fn inspect(&self, t: &Task) -> Result<bool> {
        let path = self.executor.join(&t.run);
        if !path.try_exists()? {
            return Ok(false);
        }
        let actual: Value = serde_json::from_slice(&std::fs::read(path)?)?;
        ensure!(actual == Self::receipt(t), "receipt mismatch");
        Ok(true)
    }
}
