//! G14–G17. A trusted caller supplies the authenticated actor and the live
//! authority section. Feedback never supplies its own actor or training grant.
use crate::authority::ReadSection;
use crate::*;
use crate::{local::PixelGrant, search::Library};
use anyhow::Context;
use unidock_model::Error;

fn feedback_validator() -> &'static jsonschema::Validator {
    static VALIDATOR: std::sync::OnceLock<jsonschema::Validator> = std::sync::OnceLock::new();
    VALIDATOR.get_or_init(|| {
        let schema: Value =
            serde_json::from_str(include_str!("../../../../schemas/host/v1/feedback.json"))
                .expect("feedback schema json");
        jsonschema::validator_for(&schema).expect("feedback validator")
    })
}

pub struct Review<'a> {
    pub library: Library<'a>,
    pub actor: &'a str,
}

pub struct Decision<'a> {
    pub command: &'a str,
    pub issues: &'a [String],
    pub expected_head: &'a str,
    pub replacement: Option<&'a str>,
    pub action: &'a str,
    pub evidence: &'a Value,
}

impl Review<'_> {
    async fn lock(&self, db: &mut PgConnection) -> Result<()> {
        let p = self.library.permit;
        p.check()?;
        ensure!(id(self.actor), "actor");
        crate::gate::lock_global_exclusive(db).await?;
        query("SELECT 1 FROM lib_gate WHERE ready AND epoch=$1 AND watermark=$2")
            .bind(p.epoch)
            .bind(&p.watermark)
            .fetch_one(db)
            .await?;
        Ok(())
    }

    pub async fn report(
        &self,
        db: &mut PgConnection,
        cmd: &Value,
        grants: &[PixelGrant],
    ) -> Result<String> {
        ensure!(
            json_encoded_len(cmd)? <= 4096 && feedback_validator().is_valid(cmd),
            Error::BadSchema
        );
        let p = self.library.permit;
        let command = cmd["command"].as_str().context("command")?;
        let category = cmd["category"].as_str().context("category")?;
        let proof = digest(&json!([p.source, self.actor, cmd]));
        if let Some((issue, old)) = sqlx::query_as::<_, (String, Vec<u8>)>(
            "SELECT issue::text,proof::bytea FROM pol_finding WHERE reporter=$1 AND command=$2",
        )
        .bind(self.actor)
        .bind(command)
        .fetch_optional(&mut *db)
        .await?
        {
            ensure!(old == proof, Error::Conflict);
            let section = self.authorize(db, std::slice::from_ref(&issue)).await?;
            ensure!(
                self.basis(db, &issue, grants, &[], &section).await?,
                "basis"
            );
            return Ok(issue);
        }
        let run = cmd["run"].as_str().context("run")?;
        let answer = self.library.outcome(db, run, grants).await?;
        let w = &answer["windows"][cmd["window"].as_u64().context("window")? as usize];
        let job = w["job"].as_str().context("job")?;
        let item = cmd["item"].as_str().context("item")?;
        let result = w["outcomes"]
            .as_array()
            .context("targets")?
            .iter()
            .find(|o| o["item"] == item)
            .context("not a target")?;
        let address = &w["observations"][item]["address"];
        let snap = address["snap"].as_str().context("snap")?;
        let root = match category {
            "reader" | "ocr" => address["ref"].as_str().context("ref")?,
            "analysis" => result["id"].as_str().context("candidate")?,
            "consumer" => &format!("consumer-{}", hash(cmd["proposal"].to_string())),
            _ => "*",
        };
        let mut tx = db.begin().await?;
        self.lock(&mut tx).await?;
        if category == "consumer" {
            query("INSERT INTO pol_influence VALUES($1,$2,$3,'projection') ON CONFLICT DO NOTHING")
                .bind(snap)
                .bind(root)
                .bind(format!("effect-{}", hash(command)))
                .execute(&mut *tx)
                .await?;
        }
        let issue: String =
            query_scalar("SELECT report_issue($1,uuidv7()::text,$2,$3,$4,$5,$6,$7)::text")
                .bind(p.epoch)
                .bind(self.actor)
                .bind(command)
                .bind(snap)
                .bind(root)
                .bind(category)
                .bind(&proof)
                .fetch_one(&mut *tx)
                .await?;
        query(
            "INSERT INTO rev_amendment(issue,job,item,observation,method,proposal,reason)
          VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT(issue) DO NOTHING",
        )
        .bind(&issue)
        .bind(job)
        .bind(item)
        .bind(json!({"v":1,"inputs":w["observations"],"result":result,"run":run}))
        .bind(digest(&answer["scope"]["method"]))
        .bind(&cmd["proposal"])
        .bind(cmd["reason"].as_str())
        .execute(&mut *tx)
        .await?;
        query("SELECT keep_source($1,$2,r.sha,$3,'review',$4) FROM lib_snapshot s JOIN lib_revision r USING(rev)
            WHERE s.snap=$5 AND EXISTS(SELECT FROM lib_replica y WHERE y.sha=r.sha AND y.state='held')")
            .bind(p.epoch).bind(&issue).bind(self.actor).bind(proof).bind(snap).execute(&mut *tx).await?;
        p.check()?;
        tx.commit().await?;
        Ok(issue)
    }

    async fn authorize(&self, db: &mut PgConnection, issues: &[String]) -> Result<ReadSection> {
        let revisions: Vec<String> = query_scalar(
            "SELECT DISTINCT s.rev::text FROM rev_amendment a JOIN wrk_input i USING(job)
             JOIN lib_snapshot s USING(snap) WHERE a.issue=ANY($1)",
        )
        .bind(issues)
        .fetch_all(&mut *db)
        .await?;
        self.library.authorize_reads(db, revisions).await
    }

    // Isolated inspection only. Never return disputed values or bytes.
    async fn basis(
        &self,
        db: &mut PgConnection,
        issue: &str,
        grants: &[PixelGrant],
        group: &[String],
        section: &ReadSection,
    ) -> Result<bool> {
        let p = self.library.permit;
        let observation: Value =
            query_scalar("SELECT observation FROM rev_amendment WHERE issue=$1")
                .bind(issue)
                .fetch_one(&mut *db)
                .await?;
        let rows = query(include_str!("../../sql/review-basis.sql"))
            .bind(issue)
            .bind(&p.source)
            .bind(group)
            .fetch_all(&mut *db)
            .await?;
        let inputs = observation["inputs"].as_object().context("inputs")?;
        ensure!(!inputs.is_empty() && inputs.len() == rows.len(), "basis");
        let mut intact = true;
        for row in rows {
            let item: &str = row.get(6);
            let input = inputs.get(item).context("input")?;
            ensure!(digest(input) == row.get::<Vec<u8>, _>(7), "observation");
            let a = &input["address"];
            let (source, c, _) = binding(db, row.get(3)).await?;
            ensure!(source == p.source, Error::Denied);
            let auth = section.require(&source, &c)?;
            ensure!(
                auth.source == p.source
                    && auth.epoch == p.epoch
                    && auth.watermark == p.watermark
                    && !auth.denied_anchors.contains(&row.get(0))
                    && auth.check().is_ok(),
                Error::Denied
            );
            if let Some(crop) = row.get::<Value, _>(1)["crop"].as_array() {
                let area: [i64; 4] = serde_json::from_value(json!(crop))?;
                let mut matching = grants.iter().filter(|g| json!(g.address) == *a);
                let g = matching.next().context(Error::Denied)?;
                ensure!(matching.next().is_none(), "grant conflict");
                unidock_core::check_scope("DerivedPixels", Some(area), g.allowed, false, false)?;
            }
            intact &= row.get::<bool, _>(5);
        }
        p.check()?;
        Ok(intact)
    }

    pub async fn eligible(
        &self,
        db: &mut PgConnection,
        issue: &str,
        purpose: &str,
        processor: &str,
        grants: &[PixelGrant],
    ) -> Result<bool> {
        let p = self.library.permit;
        let section = self.authorize(db, &[issue.to_string()]).await?;
        if !self.basis(db, issue, grants, &[], &section).await? {
            return Ok(false);
        }
        let allowed = query_scalar(include_str!("../../sql/eligible.sql"))
            .bind(issue)
            .bind(&p.source)
            .bind(purpose)
            .bind(processor)
            .bind(p.epoch)
            .bind(&p.watermark)
            .fetch_one(db)
            .await?;
        p.check()?;
        section.check()?;
        Ok(allowed)
    }
    pub async fn decide(
        &self,
        db: &mut PgConnection,
        d: Decision<'_>,
        grants: &[PixelGrant],
    ) -> Result<()> {
        let p = self.library.permit;
        ensure!(
            !d.issues.is_empty()
                && d.issues.len() <= 32
                && id(d.command)
                && d.evidence.to_string().len() <= 8192
                && d.evidence
                    .as_object()
                    .is_some_and(|o| o.len() == d.issues.len()
                        && d.issues.iter().all(|i| o
                            .get(i)
                            .and_then(Value::as_str)
                            .is_some_and(|s| s.len() == 64 && hex::decode(s).is_ok()))),
            "proof"
        );
        let section = self.authorize(db, d.issues).await?;
        let mut tx = db.begin().await?;
        self.lock(&mut tx).await?;
        for i in d.issues {
            let intact = self.basis(&mut tx, i, grants, d.issues, &section).await?;
            ensure!(intact || d.action == "blocked", "unavailable basis");
        }
        let rows = query(include_str!("../../sql/active-review.sql"))
            .bind(d.issues)
            .bind(&p.source)
            .bind(self.actor)
            .fetch_all(&mut *tx)
            .await?;
        ensure!(rows.len() == d.issues.len(), Error::Denied);
        let snap: &str = rows[0].get(1);
        let details = json!({"issues":d.issues,"head":d.expected_head,"replacement":d.replacement,
            "historical_superseded":snap!=d.expected_head,"proofs":d.evidence});
        let proof = digest(&json!([self.actor, d.command, d.action, details]));
        let prior: Vec<Vec<u8>> = query_scalar(
            "SELECT proof::bytea FROM rev_review_action WHERE actor=$1 AND command=$2",
        )
        .bind(self.actor)
        .bind(d.command)
        .fetch_all(&mut *tx)
        .await?;
        if !prior.is_empty() {
            ensure!(
                prior.len() == rows.len() && prior.iter().all(|v| *v == proof),
                Error::Conflict
            );
            return Ok(());
        }
        let mut layers = false;
        for row in &rows {
            let state: &str = row.get(3);
            ensure!(
                row.get::<&str, _>(4) != self.actor
                    && row.get::<&str, _>(1) == snap
                    && row.get::<&str, _>(5) == d.expected_head,
                "stale or self review"
            );
            ensure!(
                match d.action {
                    "fixed" => state == "checking",
                    "withdrawn" => state == "fixed",
                    "checking" => matches!(state, "open" | "blocked"),
                    "dismissed" | "blocked" => matches!(state, "open" | "checking" | "blocked"),
                    _ => false,
                },
                "transition"
            );
            layers |= matches!(row.get::<&str, _>(2), "reader" | "ocr");
            query("INSERT INTO rev_review_action(issue,actor,command,action,details,proof) VALUES($1,$2,$3,$4,$5,$6)")
                .bind(row.get::<&str,_>(0)).bind(self.actor).bind(d.command).bind(d.action).bind(&details)
                .bind(&proof).execute(&mut *tx).await?;
        }
        if d.action == "fixed" && layers {
            let replacement = d.replacement.context("replacement")?;
            ensure!(
                query_scalar::<_, bool>(include_str!("../../sql/replacement.sql"))
                    .bind(replacement)
                    .bind(snap)
                    .bind(d.issues)
                    .fetch_one(&mut *tx)
                    .await?,
                "replacement"
            );
            query("SELECT resolve_layers($1,$2,$3::text[]::fs.ident[],$4,$5)")
                .bind(p.epoch)
                .bind(snap)
                .bind(d.issues)
                .bind(replacement)
                .bind(&proof)
                .execute(&mut *tx)
                .await?;
        } else {
            ensure!(d.replacement.is_none(), "unexpected replacement");
            for row in &rows {
                let issue: &str = row.get(0);
                if d.action == "withdrawn" {
                    // A reversal cannot resurrect a known-bad snapshot.
                    query("SELECT report_issue($1,uuidv7()::text,$2,$3,$4,'*','unknown',$5)")
                        .bind(p.epoch)
                        .bind(self.actor)
                        .bind(hash(json!([d.command, issue]).to_string()))
                        .bind(d.expected_head)
                        .bind(&proof)
                        .execute(&mut *tx)
                        .await?;
                } else {
                    if d.action == "fixed" {
                        ensure!(
                            !row.get::<bool, _>(6) || d.expected_head != snap,
                            "whole_snapshot"
                        );
                        if row.get::<&str, _>(2) == "analysis" {
                            ensure!(
                                query_scalar::<_, bool>(include_str!("../../sql/recheck.sql"))
                                    .bind(issue)
                                    .bind(d.expected_head)
                                    .bind(&p.source)
                                    .bind(hex::decode(
                                        d.evidence[issue].as_str().context("proof")?
                                    )?)
                                    .fetch_one(&mut *tx)
                                    .await?,
                                "new run required"
                            );
                        }
                    }
                    query("SELECT resolve_issue($1,$2,$3,NULL,$4)")
                        .bind(p.epoch)
                        .bind(issue)
                        .bind(d.action)
                        .bind(&proof)
                        .execute(&mut *tx)
                        .await?;
                }
            }
        }
        p.check()?;
        section.check()?;
        tx.commit().await?;
        Ok(())
    }
}

#[cfg(feature = "lab")]
impl Review<'_> {
    /// Recover only a verified pixel target for a trusted local selector.
    /// No background export. The caller must also hold the live external grant
    /// through use. The original observation may refer to a superseded layer.
    pub async fn pixel_example(
        &self,
        db: &mut PgConnection,
        issue: &str,
        purpose: &str,
        processor: &str,
        grants: &[PixelGrant],
    ) -> Result<Value> {
        use unidock_core::local::Input;
        ensure!(
            self.eligible(db, issue, purpose, processor, grants).await?,
            "training denied"
        );
        let section = self.authorize(db, &[issue.to_owned()]).await?;
        let mut tx = db.begin().await?;
        let p = self.library.permit;
        crate::gate::lock_global_shared(&mut tx).await?;
        query("SELECT 1 FROM lib_gate WHERE ready AND epoch=$1 AND watermark=$2")
            .bind(p.epoch)
            .bind(&p.watermark)
            .fetch_one(&mut *tx)
            .await?;
        ensure!(
            self.basis(&mut tx, issue, grants, &[], &section).await?,
            "basis"
        );
        let row = query(
            "SELECT a.item::text,a.observation,a.proposal,encode(a.method,'hex'),
              b.codec,b.body, f.kind, d.actor::text, encode(d.proof,'hex'),f.reporter::text,
              encode(rr.blob_sha,'hex')
            FROM rev_amendment a JOIN pol_finding f USING(issue)
            JOIN rev_review_action d ON d.issue=a.issue AND d.action='fixed'
            JOIN wrk_input i ON (i.job,i.item)=(a.job,a.item)
            JOIN lib_anchor u ON (u.snap,u.ref)=(i.snap,i.ref)
            JOIN lib_block b ON (b.snap,b.part,b.n)=(u.snap,u.part,u.n)
            LEFT JOIN fs.lib_ir_raster_ref rr ON (rr.snap,rr.part,rr.anchor_ref)=(u.snap,u.part,u.ref)
            JOIN lib_snapshot s ON s.snap=i.snap JOIN lib_revision r USING(rev)
            WHERE a.issue=$1 AND i.role='target' AND (b.codec='png1' OR rr.blob_sha IS NOT NULL)
              AND s.state IN ('sealed','superseded') AND u.locator=b.bounds AND f.kind IN ('ocr','consumer')
              AND (a.observation->'inputs'->a.item->>'original_sha')=encode(r.sha,'hex')
              AND (a.observation->'inputs'->a.item->'address'->'selector')=u.locator",
        )
        .bind(issue)
        .fetch_one(&mut *tx)
        .await?;
        let item: &str = row.get(0);
        let observation: Value = row.get(1);
        let input = &observation["inputs"][item];
        let i = Input {
            item: item.to_owned(),
            address: serde_json::from_value(input["address"].clone())?,
            crop: serde_json::from_value(input["value"]["crop"].clone())?,
        };
        let block_codec: &str = row.get(4);
        let blob_sha_hex: Option<String> = row.get(10);
        let pixel_bytes = if block_codec == "png1" {
            row.get::<Vec<u8>, _>(5)
        } else if let Some(sha_hex) = blob_sha_hex {
            crate::pages::read_blob_bytes(&sha_hex)?
        } else {
            anyhow::bail!(Error::Corrupt)
        };
        let pixels = crate::local::pixels::observe(&i, grants, &pixel_bytes)?;
        for key in ["tile_sha", "pixels_sha", "crop"] {
            ensure!(pixels[key] == input["value"][key], "crop mismatch");
        }
        let grant: Value = query_scalar(
            "SELECT jsonb_build_object('id',grant_id,'expires',expires)
          FROM eligible_amendment WHERE issue=$1 AND source=$2 AND purpose=$3 AND processor=$4
          ORDER BY grant_id LIMIT 1",
        )
        .bind(issue)
        .bind(&p.source)
        .bind(purpose)
        .bind(processor)
        .fetch_one(&mut *tx)
        .await?;
        let value = json!({"v":1,"issue":issue,"source":p.source,"purpose":purpose,"processor":processor,
            "grant":grant,"observation":observation,"item":item,"pixels":pixels,
            "proposal":row.get::<Value,_>(2),"method":row.get::<&str,_>(3),"kind":row.get::<&str,_>(6),
            "reviewer":row.get::<&str,_>(7),"review_sha":row.get::<&str,_>(8),"author":row.get::<&str,_>(9)});
        p.check()?;
        section.check()?;
        tx.commit().await?;
        Ok(value)
    }
}
