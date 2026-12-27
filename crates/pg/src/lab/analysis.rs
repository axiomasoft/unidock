use super::*;
use anyhow::Context;
use unidock_core::{Permit, PolicyGate};
use unidock_model::Error;

pub struct Task {
    pub run: String,
    pub job: String,
    pub plan: Value,
    pub grid: Value,
    pub base: Address,
    pub command: HostCommand,
    pub lease: blocks::Lease,
}
pub async fn open(
    db: &mut PgConnection,
    c: &HostCommand,
    a: &Address,
    key: &str,
    p: &Permit,
) -> Result<String> {
    resolve(db, c, &a.rev, p).await?;
    let fp = digest(&json!([
        a.space,
        a.rev,
        a.snap,
        a.part,
        a.anchor,
        "test",
        profile()
    ]));
    let run = query_scalar("SELECT open_run($1,uuidv7()::text,$2,'test',$3,$4,$5,$6)::text")
        .bind(p.epoch)
        .bind(&a.snap)
        .bind(digest(&profile()))
        .bind(key)
        .bind(fp)
        .bind(profile())
        .fetch_one(db)
        .await?;
    p.check()?;
    Ok(run)
}
pub async fn plan(
    db: &mut PgConnection,
    c: HostCommand,
    a: Address,
    key: &str,
    policy: &impl PolicyGate,
) -> Result<Task> {
    let p = policy.require(&c, "plan")?;
    let run = open(db, &c, &a, key, &p).await?;
    let job = format!("analyze-{run}");
    let mut grid = json!({});
    let mut inputs = vec![];
    for item in ["E3", "F3", "D3"] {
        let mut addr = a.clone();
        addr.selector.cell = item.into();
        let cell = blocks::read(db, &p, &c, &addr).await?;
        inputs.push(
            json!({"item":item,"address":addr,"digest":hash(cell.to_string()),"mode":"grid",
 "grant_scope":{"whole_allowed":false,"attachments_allowed":false,"grant_box":null,"proof":p.proof},
 "payload_kind":"DerivedGrid","crop_box":null,"synthetic_fill_only":true}),
        );
        grid[item] = cell;
    }
    let plan = json!({"v":1,"job":job,"run":run,"profile":hash(profile().to_string()),
 "output_schema":hash(include_bytes!("../../../../schemas/v1/answer.json")),"targets":["E3","F3"],"context":["D3"],
 "inputs":inputs,"max_bytes":8192,"deadline_ms":5000});
    ensure!(json!([plan, grid]).to_string().len() <= 8192, Error::Limit);
    static TASK_SCHEMA: std::sync::OnceLock<jsonschema::Validator> = std::sync::OnceLock::new();
    let task_validator = TASK_SCHEMA.get_or_init(|| {
        let schema: Value = serde_json::from_str(include_str!("../../../../schemas/v1/task.json"))
            .expect("task schema");
        jsonschema::validator_for(&schema).expect("task validator")
    });
    ensure!(task_validator.is_valid(&plan), "task schema");
    let mut tx = db.begin().await?;
    query("SELECT guard($1)")
        .bind(p.epoch)
        .execute(&mut *tx)
        .await?;
    query("INSERT INTO wrk_job(job,snap,part,run,stage,work_sha,epoch,state) VALUES($1,$2,$3,$4,'analyze',$5,$6,'ready')")
 .bind(&job).bind(&a.snap).bind(&a.part).bind(&run).bind(digest(&plan)).bind(p.epoch).execute(&mut *tx).await?;
    for input in inputs {
        let key = input["item"].as_str().context("key")?;
        query("INSERT INTO wrk_input VALUES($1,$2,$3,$4,$5,$6,$7)")
            .bind(&job)
            .bind(key)
            .bind(&a.snap)
            .bind(&a.anchor)
            .bind(&input["address"]["selector"])
            .bind(if key == "D3" { "context" } else { "target" })
            .bind(digest(&grid[key]))
            .execute(&mut *tx)
            .await?;
    }
    query("SELECT activate($1,$2,$3)")
        .bind(p.epoch)
        .bind(&run)
        .bind(digest(&plan))
        .execute(&mut *tx)
        .await?;
    p.check()?;
    tx.commit().await?;
    let mut tx = db.begin().await?;
    let (claimed, part, fence): (String, String, i64) =
        sqlx::query_as("SELECT job::text,part::text,fence FROM claim($1,'worker',60)")
            .bind(p.epoch)
            .fetch_one(&mut *tx)
            .await?;
    ensure!(claimed == job, "unexpected lease");
    tx.commit().await?;
    let lease = blocks::Lease {
        job: claimed,
        part,
        fence,
        epoch: p.epoch,
        done: false,
    };
    Ok(Task {
        run,
        job,
        plan,
        grid,
        base: a,
        command: c,
        lease,
    })
}
impl Task {
    pub fn literal(&self) -> Value {
        let items: Vec<_> = ["E3", "F3"]
            .iter()
            .map(|k| json!({"item":k,"lexeme":self.grid[k]["cache"]["lexeme"]}))
            .collect();
        json!({"v":1,"job":self.job,"items":items,"gaps":[]})
    }
    pub fn attempt(&self) -> String {
        format!("attempt-{}", self.run)
    }
    pub fn bundle(&self) -> Vec<u8> {
        digest(&json!([self.plan, self.grid]))
    }
    pub async fn verify(&self, db: &mut PgConnection, p: &Permit) -> Result<()> {
        ensure!(p.epoch == self.lease.epoch, Error::Denied);
        for input in self.plan["inputs"].as_array().context("inputs")? {
            let crop: Option<[i64; 4]> = serde_json::from_value(input["crop_box"].clone())?;
            unidock_core::check_scope(
                input["payload_kind"].as_str().context("kind")?,
                crop,
                [0, 0, 100, 100],
                false,
                false,
            )?;
            ensure!(input["payload_kind"] == "DerivedGrid", Error::Denied);
        }
        let valid: bool = query_scalar(
            "SELECT work_sha=$2 AND fence=$3 AND eligible(job,$4) FROM wrk_job WHERE job=$1",
        )
        .bind(&self.job)
        .bind(digest(&self.plan))
        .bind(self.lease.fence)
        .bind(p.epoch)
        .fetch_one(&mut *db)
        .await?;
        ensure!(valid, Error::Denied);
        for item in ["E3", "F3", "D3"] {
            let mut addr = self.base.clone();
            addr.selector.cell = item.into();
            ensure!(
                blocks::read(db, p, &self.command, &addr).await? == self.grid[item],
                Error::Denied
            );
        }
        Ok(())
    }
    pub async fn publish(
        &self,
        db: &mut PgConnection,
        p: &Permit,
        answer: &Value,
        remote: bool,
    ) -> Result<()> {
        static ANSWER_SCHEMA: std::sync::OnceLock<jsonschema::Validator> =
            std::sync::OnceLock::new();
        let answer_validator = ANSWER_SCHEMA.get_or_init(|| {
            let schema: Value =
                serde_json::from_str(include_str!("../../../../schemas/v1/answer.json"))
                    .expect("answer schema");
            jsonschema::validator_for(&schema).expect("answer validator")
        });
        ensure!(answer_validator.is_valid(answer), "answer schema");
        validate_answer(&self.plan, &self.grid, answer, Some("mock"))?;
        let mut tx = db.begin().await?;
        query("SELECT guard($1)")
            .bind(p.epoch)
            .execute(&mut *tx)
            .await?;
        self.verify(&mut tx, p).await?;
        let attempt = remote.then(|| self.attempt());
        for item in ["E3", "F3"] {
            let proof = digest(&self.grid[item]["cache"]["lexeme"]);
            let id = format!("{}-{item}", self.job);
            query(
                "INSERT INTO wrk_outcome(job,item,attempt,state,proof) VALUES($1,$2,$3,'candidate',$4)",
            )
            .bind(&self.job)
            .bind(item)
            .bind(&attempt)
            .bind(&proof)
            .execute(&mut *tx)
            .await?;
            let payload =
                json!({"lexeme":self.grid[item]["cache"]["lexeme"],"selector":{"cell":item}});
            query("INSERT INTO wrk_candidate VALUES($1,$2,$3,$4,$5,NULL)")
                .bind(&id)
                .bind(&self.job)
                .bind(item)
                .bind(payload)
                .bind(digest(&profile()))
                .execute(&mut *tx)
                .await?;
            query("INSERT INTO wrk_evidence VALUES($1,$2,$3,'literal',$4)")
                .bind(id)
                .bind(&self.job)
                .bind(item)
                .bind(proof)
                .execute(&mut *tx)
                .await?;
        }
        if remote {
            query("SELECT decide($1,$2,$3,'accepted',$4,$5)")
                .bind(p.epoch)
                .bind(&self.job)
                .bind(attempt)
                .bind(&self.run)
                .bind(digest(answer))
                .execute(&mut *tx)
                .await?;
        } else {
            let n=query("UPDATE wrk_job SET state='done',worker=NULL,expires=NULL WHERE job=$1 AND worker='worker' AND fence=$2 AND epoch=$3 AND state='leased' AND expires>clock_timestamp() AND eligible(job,$3) AND NOT EXISTS(SELECT FROM wrk_attempt WHERE job=$1)")
 .bind(&self.job).bind(self.lease.fence).bind(p.epoch).execute(&mut *tx).await?.rows_affected();
            ensure!(n == 1, "LostLease");
            query("INSERT INTO wrk_event(eid,rev,snap,run,kind,epoch,proof) VALUES(uuidv7()::text,$1,$2,$3,'run.updated',$4,$5)").bind(&self.base.rev).bind(&self.base.snap).bind(&self.run).bind(p.epoch).bind(digest(answer)).execute(&mut *tx).await?;
        }
        ensure!(query("UPDATE wrk_run SET state='complete' WHERE run=$1 AND state='active' AND epoch=$2 AND NOT EXISTS(SELECT FROM wrk_job WHERE run=$1 AND state<>'done')").bind(&self.run).bind(p.epoch).execute(&mut *tx).await?.rows_affected()==1,"run");
        p.check()?;
        tx.commit().await?;
        Ok(())
    }
}
