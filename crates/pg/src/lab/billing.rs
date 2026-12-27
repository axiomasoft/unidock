use super::*;
use analysis::Task;
use unidock_core::{Permit, PolicyGate};
impl Task {
    pub async fn reserve(
        &self,
        db: &mut PgConnection,
        policy: &impl PolicyGate,
        ttl_ms: i32,
    ) -> Result<()> {
        let p = policy.require(&self.command, "reserve")?;
        self.verify(db, &p).await?;
        query("SELECT reserve($1,$2,'worker',$3,$4,$5,'offline',$6,$7,'mock','wallet',10,clock_timestamp()+$8::int*interval '1 millisecond')")
 .bind(p.epoch).bind(&self.job).bind(self.lease.fence).bind(self.attempt()).bind(digest(&channel())).bind(&self.run).bind(self.bundle()).bind(ttl_ms).execute(db).await?;
        Ok(())
    }
    fn token(&self, p: &Permit, op: &str) -> Value {
        json!({"epoch":p.epoch,"watermark":p.watermark,"action":op,"attempt":self.attempt(),"bundle":hex::encode(self.bundle()),"proof":p.proof,"signature":"offline-policy"})
    }
    pub async fn arm(&self, db: &mut PgConnection, policy: &impl PolicyGate) -> Result<()> {
        let p = policy.require(&self.command, "arm")?;
        self.verify(db, &p).await?;
        query("SELECT arm($1,$2,'worker',$3,$4,$5::jsonb||jsonb_build_object('expires_at',clock_timestamp()+interval '3 seconds'))")
 .bind(p.epoch).bind(&self.job).bind(self.lease.fence).bind(self.attempt()).bind(self.token(&p,"arm")).execute(db).await?;
        p.check()
    }
    pub async fn call_step(
        &self,
        db: &mut PgConnection,
        policy: &impl PolicyGate,
    ) -> Result<Permit> {
        let p = policy.require(&self.command, "call.armed")?;
        self.verify(db, &p).await?;
        let fresh:bool=query_scalar("SELECT step_record($1,$2,$3,'call.armed',$4,$5::jsonb||jsonb_build_object('expires_at',clock_timestamp()+interval '3 seconds'))")
 .bind(p.epoch).bind(self.attempt()).bind(sha(&p.proof)).bind(json!({"grant_sha":p.proof})).bind(self.token(&p,"call.armed")).fetch_one(db).await?;
        ensure!(fresh, "reconcile");
        p.check()?;
        Ok(p)
    }
    pub async fn received(
        &self,
        db: &mut PgConnection,
        policy: &impl PolicyGate,
        answer: &Value,
        model: Option<&str>,
    ) -> Result<String> {
        let facts = json!({"unit":"USD-8","amount":"1","cost_confirmed":true,"physical_calls":1});
        let armed:bool=query_scalar("SELECT EXISTS(SELECT FROM wrk_attempt a JOIN wrk_observation o ON a.id=o.attempt
        WHERE a.id=$1 AND a.job=$2 AND a.send_key=$3 AND a.bundle=$4 AND a.channel=$5 AND o.kind='call.armed')")
            .bind(self.attempt()).bind(&self.job).bind(&self.run).bind(self.bundle()).bind(digest(&channel())).fetch_one(&mut *db).await?;
        ensure!(armed, "receipt mismatch");
        let proof = digest(&json!([
            self.attempt(),
            self.run,
            model,
            facts,
            hash(answer.to_string())
        ]));
        let receipt = json!({
            "v":1,"attempt":self.attempt(),"job":self.job,"channel":hash(channel().to_string()),
            "send_key":self.run,"bundle":hex::encode(self.bundle()),"ticket":self.run,
            "request_sha":hex::encode(self.bundle()),"status":"received","model":model,
            "response_sha":hash(answer.to_string()),"physical":[self.run],
            "unit":"USD-8","amount":"1","proof":hex::encode(&proof),"visibility":"accessed",
            "usage":{"launches":1,"input_tokens":null,"output_tokens":null,"total_tokens":null,
                     "cache_read":null,"cache_write":null,"thinking":null,"duration_ms":null,
                     "physical_calls":1,"quota_remaining":null},
            "cost_confirmed":true,"requested_model":"mock"
        });
        static RECEIPT_SCHEMA: std::sync::OnceLock<jsonschema::Validator> =
            std::sync::OnceLock::new();
        let validator = RECEIPT_SCHEMA.get_or_init(|| {
            let schema: Value =
                serde_json::from_str(include_str!("../../../../schemas/v1/receipt.json"))
                    .expect("receipt schema");
            jsonschema::validator_for(&schema).expect("receipt validator")
        });
        ensure!(validator.is_valid(&receipt), "receipt schema");
        query("SELECT observe($1,$2,'received',$3,$4,$5,$6,$7)")
            .bind(self.attempt())
            .bind(&proof)
            .bind(facts)
            .bind(&self.run)
            .bind(self.bundle())
            .bind(model)
            .bind(digest(answer))
            .execute(&mut *db)
            .await?;
        let permit = policy.require(&self.command, "validate");
        let decision = match permit {
            Ok(p) if p.epoch == self.lease.epoch => {
                if validate_answer(&self.plan, &self.grid, answer, model).is_ok() {
                    self.publish(db, &p, answer, true).await?;
                    "accepted"
                } else {
                    "invalid"
                }
            }
            _ => "denied",
        };
        if decision != "accepted" {
            query("SELECT decide($1,$2,$3,$4,NULL,$5)")
                .bind(self.lease.epoch)
                .bind(&self.job)
                .bind(self.attempt())
                .bind(decision)
                .bind(proof)
                .execute(db)
                .await?;
        }
        Ok(decision.into())
    }
    pub async fn settle(&self, db: &mut PgConnection, invoice: &Value) -> Result<()> {
        ensure!(
            invoice["cost"] == 1
                && invoice["send_key"] == self.run
                && invoice["channel"] == hash(channel().to_string())
                && invoice["attempt"] == self.attempt()
                && invoice["bundle"] == hex::encode(self.bundle()),
            "invoice mismatch"
        );
        query("SELECT close_bill($1,$2,1)")
            .bind(self.attempt())
            .bind(digest(invoice))
            .execute(db)
            .await?;
        Ok(())
    }
    pub async fn release(&self, db: &mut PgConnection) -> Result<()> {
        query("SELECT close_bill($1,$2,NULL)")
            .bind(self.attempt())
            .bind(sha("release"))
            .execute(db)
            .await?;
        Ok(())
    }
    pub async fn expire(&self, db: &mut PgConnection) -> Result<()> {
        let mut tx = db.begin().await?;
        let due: bool =
            query_scalar("SELECT recovery_until<=clock_timestamp() FROM wrk_attempt WHERE id=$1")
                .bind(self.attempt())
                .fetch_one(&mut *tx)
                .await?;
        ensure!(due, "not expired");
        query("SELECT observe($1,$2,'unknown','{}')")
            .bind(self.attempt())
            .bind(sha("unknown"))
            .execute(&mut *tx)
            .await?;
        query("SELECT abandon_attempt(epoch,$1,'expired',$2) FROM lib_gate")
            .bind(self.attempt())
            .bind(sha("expired"))
            .execute(&mut *tx)
            .await?;
        tx.commit().await?;
        Ok(())
    }
}
