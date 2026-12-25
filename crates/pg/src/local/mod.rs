//! Local, bounded G5/G6 jobs share the existing immutable input, outcome,
//! candidate and evidence tables. No billing attempt or original access.
use super::*;
use crate::authority::ReadSection;
use crate::search::Library;
use anyhow::Context;
use std::collections::BTreeMap;
use unidock_core::local::*;
use unidock_model::Error;
pub(crate) mod pixels;
pub use pixels::PixelGrant;
const SCHEMA: &str = include_str!("../../../../schemas/v1/local-answer.json");

fn method(handler: &dyn LocalHandler) -> Value {
    json!({"handler":handler.manifest(),"schema_sha":hash(SCHEMA),
        "reader_adapter":hash(include_bytes!("mod.rs")),"pixel_adapter":hash(include_bytes!("pixels.rs"))})
}

pub async fn register(db: &mut PgConnection, handler: &dyn LocalHandler) -> Result<()> {
    let m = method(handler);
    let family = m["handler"]["family"].as_str().context("handler")?;
    let version = m["handler"]["version"].as_str().context("version")?;
    ensure!(
        id(family) && id(version) && m["handler"]["schema"] == "local-answer/1",
        Error::BadSchema
    );
    // A rebuild can change the adapter without changing the handler's own
    // version. Register the whole method, keeping the declared version in m.
    let spec = digest(&m);
    query(
        "INSERT INTO lib_handler VALUES($1,$2,$3,'profile',$4,'enabled') ON CONFLICT(spec) DO NOTHING",
    )
    .bind(&spec)
    .bind(family)
    .bind(hex::encode(&spec))
    .bind(&m)
    .execute(db)
    .await?;
    Ok(())
}

impl Library<'_> {
    async fn observe(
        &self,
        db: &mut PgConnection,
        i: &Input,
        section: &ReadSection,
        grants: &[PixelGrant],
    ) -> Result<Value> {
        let a = &i.address;
        let (source, c, _) = binding(db, &a.rev).await?;
        ensure!(
            source == self.permit.source && c.acl == "acl",
            Error::Denied
        );
        let p = section.require(&source, &c)?;
        ensure!(
            p.source == source
                && p.epoch == self.permit.epoch
                && p.watermark == self.permit.watermark
                && p.denied_anchors == self.permit.denied_anchors,
            Error::Denied
        );
        let (reader,version):(String,String)=sqlx::query_as("SELECT encode(reader,'hex'),h.version::text FROM lib_snapshot s
            JOIN lib_handler h ON h.spec=s.reader JOIN lib_part t USING(snap) WHERE s.snap=$1 AND t.part=$2 AND t.acl='acl'")
            .bind(&a.snap).bind(&a.part).fetch_one(&mut *db).await?;
        let value = if a.selector.get("cell").is_some() {
            ensure!(i.crop.is_none(), Error::Denied);
            let address: Address = serde_json::from_value(json!(a))?;
            let cell = blocks::read(db, p, &c, &address).await?;
            let lexeme = if cell["type"] == "s" {
                blocks::row(db, p, &c, &address).await?["strings"][&address.selector.cell].clone()
            } else {
                cell["cache"]["lexeme"].clone()
            };
            json!({"state":cell["cache"]["state"],"lexeme":lexeme,"formula_sha":hash(cell["formula"].to_string()),
                "layer":"grid","cell":cell})
        } else if a.selector["kind"] == "record" {
            let record: Address<RecordSelector> = serde_json::from_value(json!(a))?;
            let n = record.selector.path[0].parse::<u32>()?;
            ensure!(
                i.crop.is_none()
                    && record.selector.path[0] == n.to_string()
                    && a.anchor == anchor(&a.part, n),
                Error::Denied
            );
            let mut addr = json!(a);
            addr["selector"] = json!({"cell":""});
            let row = blocks::row(db, p, &c, &serde_json::from_value(addr)?).await?;
            ensure!(row["row"] == n, Error::Corrupt);
            json!({"layer":"text","state":if row["text"].is_string(){"present"}else{"unknown"},"lexeme":row["text"]})
        } else {
            let bytes = pages::read(db, p, &c, a).await?;
            match a.selector["layer"].as_str() {
                Some("darkline" | "poppler") => pixels::observe(i, grants, &bytes)?,
                Some("transform") if i.crop.is_none() => {
                    let raw: Value = serde_json::from_slice(&bytes)?;
                    let tr = &raw["records"][0];
                    ensure!(
                        jsonschema::is_valid(
                            &serde_json::from_str(include_str!(
                                "../../../../schemas/v1/transform.json"
                            ))?,
                            tr
                        ) && hash(tr.to_string()) == a.selector["transform"]
                            && tr["page"] == a.selector["page"],
                        "transform mismatch"
                    );
                    json!({"state":"transform","transform":tr})
                }
                _ => anyhow::bail!(Error::Denied),
            }
        };
        Ok(
            json!({"address":a,"original_sha":c.sha,"reader":reader,"reader_version":version,"value":value}),
        )
    }

    async fn packet(
        &self,
        db: &mut PgConnection,
        plan: &Plan,
        w: &Window,
        section: &ReadSection,
        grants: &[PixelGrant],
    ) -> Result<(Packet, Value)> {
        let mut packet = Packet {
            targets: BTreeMap::new(),
            context: BTreeMap::new(),
        };
        let mut observations = json!({});
        let mut size = 0;
        for (i, role) in w.inputs() {
            let mut observation = self.observe(db, i, section, grants).await?;
            size += observation.to_string().len();
            ensure!(size <= 1048576, Error::Limit);
            let value = observation["value"].clone();
            if role == "target" {
                let (profile, why) = plan.route(i, &value);
                observation["profile"] = json!(profile);
                observation["selection"] = json!(why);
                packet.targets.insert(i.item.clone(), (profile, value));
            } else {
                packet.context.insert(i.item.clone(), value);
            }
            observation["value"].as_object_mut().unwrap().remove("rgb");
            observations[&i.item] = observation;
        }
        for (i, _) in w.inputs() {
            if i.crop.is_some() {
                pixels::validate_transform(&i.address, w, &observations)?;
            }
            let cell = &observations[&i.item]["value"]["cell"];
            if let Some(master) = cell["master_cell"].as_str() {
                ensure!(
                    w.context.iter().any(|m| m.address.snap == i.address.snap
                        && m.address.part == i.address.part
                        && m.address.selector["cell"] == master
                        && m.address.anchor == cell["master_anchor"]),
                    "master required"
                );
            }
        }
        Ok((packet, observations))
    }

    async fn open_local(
        &self,
        db: &mut PgConnection,
        snap: &str,
        key: &str,
        scope: &Value,
    ) -> Result<(String, bool)> {
        let p = self.permit;
        p.check()?;
        let fp = digest(&json!([scope, p.source, p.epoch]));
        let run: String =
            query_scalar("SELECT open_run($1,uuidv7()::text,$2,$3,$4,$5,$6,$7)::text")
                .bind(p.epoch)
                .bind(snap)
                .bind(&p.source)
                .bind(digest(&scope["method"]))
                .bind(key)
                .bind(fp)
                .bind(scope)
                .fetch_one(&mut *db)
                .await?;
        let planning: bool = query_scalar("SELECT state='planning' FROM wrk_run WHERE run=$1")
            .bind(&run)
            .fetch_one(&mut *db)
            .await?;
        Ok((run, planning))
    }

    pub async fn analyze(
        &self,
        db: &mut PgConnection,
        key: &str,
        plan: &Plan,
        handler: &dyn LocalHandler,
        grants: &[PixelGrant],
    ) -> Result<String> {
        ensure!(id(key), Error::BadSchema);
        let order = plan.order()?;
        let a = &plan.windows[0].targets[0].address;
        let p = self.permit;
        let spec = method(handler);
        let scope = json!({"v":1,"plan":plan,"method":spec});
        // Validate the request and perform idempotent replay before any computation.
        // Discard the provisional planning row. Only a complete, revalidated
        // local computation is published. This path forbids external side effects.
        let revisions = || {
            plan.windows
                .iter()
                .flat_map(Window::inputs)
                .map(|(i, _)| i.address.rev.clone())
                .collect::<std::collections::BTreeSet<_>>()
        };
        let section = self.authorize_reads(db, revisions()).await?;
        let mut initial = db.begin().await?;
        let (run, planning) = self.open_local(&mut initial, &a.snap, key, &scope).await?;
        if !planning {
            self.restore(&mut initial, &run, &section, grants).await?;
            p.check()?;
            section.check()?;
            initial.commit().await?;
            return Ok(run);
        }
        initial.rollback().await?;
        let schema = serde_json::from_str(SCHEMA)?;
        let mut computed = Vec::new();
        let mut size = 0;
        for n in order {
            let w = &plan.windows[n];
            ensure!(
                w.targets.iter().all(|i| i.address.snap == a.snap),
                "foreign target"
            );
            let mut read = db.begin().await?;
            query("SELECT guard($1)")
                .bind(p.epoch)
                .execute(&mut *read)
                .await?;
            let (packet, obs) = self.packet(&mut read, plan, w, &section, grants).await?;
            read.commit().await?;
            size += obs.to_string().len();
            ensure!(size <= 4 << 20, Error::Limit);
            p.check()?;
            section.check()?;
            let answers = handler.execute(&packet)?;
            p.check()?;
            ensure!(
                jsonschema::is_valid(&schema, &json!(answers)),
                "answer schema"
            );
            validate(&packet, &answers)?;
            computed.push((n, digest(&obs), answers));
        }
        ensure!(method(handler) == spec, "handler changed");
        drop(section);
        let section = self.authorize_reads(db, revisions()).await?;
        let mut tx = db.begin().await?;
        let (run, planning) = self.open_local(&mut tx, &a.snap, key, &scope).await?;
        if !planning {
            self.restore(&mut tx, &run, &section, grants).await?;
        } else {
            let mut jobs = Vec::new();
            for (n, expected, answers) in computed {
                let w = &plan.windows[n];
                let job = format!("{run}-{n}");
                let (_, obs) = self.packet(&mut tx, plan, w, &section, grants).await?;
                ensure!(digest(&obs) == expected, "input changed");
                query(
                    "INSERT INTO wrk_job(job,snap,part,run,stage,work_sha,epoch,state)
                    VALUES($1,$2,$3,$4,'analyze',$5,$6,'ready')",
                )
                .bind(&job)
                .bind(&a.snap)
                .bind(&w.targets[0].address.part)
                .bind(&run)
                .bind(digest(&json!([job, obs])))
                .bind(p.epoch)
                .execute(&mut *tx)
                .await?;
                for (i, role) in w.inputs() {
                    query("INSERT INTO wrk_input VALUES($1,$2,$3,$4,$5,$6,$7)")
                        .bind(&job)
                        .bind(&i.item)
                        .bind(&i.address.snap)
                        .bind(&i.address.anchor)
                        .bind(json!({"selector":i.address.selector,"crop":i.crop}))
                        .bind(role)
                        .bind(digest(&obs[&i.item]))
                        .execute(&mut *tx)
                        .await?;
                }
                for prior in &w.prior {
                    query("INSERT INTO wrk_dependency VALUES($1,$2,'window')")
                        .bind(&job)
                        .bind(format!("{run}-{prior}"))
                        .execute(&mut *tx)
                        .await?;
                }
                jobs.push((n, job, answers, obs));
            }
            query("SELECT activate($1,$2,$3)")
                .bind(p.epoch)
                .bind(&run)
                .bind(digest(&scope))
                .execute(&mut *tx)
                .await?;
            let mut partial = false;
            for (n, job, answers, obs) in jobs {
                p.check()?;
                ensure!(query("UPDATE wrk_job SET state='leased',worker='local',expires=clock_timestamp()+interval '4 seconds',
                    fence=fence+1 WHERE job=$1 AND state='ready' AND eligible(job,$2)
                    AND NOT EXISTS(SELECT FROM wrk_dependency d JOIN wrk_job j ON j.job=d.prior WHERE d.job=$1 AND j.state<>'done')")
                    .bind(&job).bind(p.epoch).execute(&mut *tx).await?.rows_affected()==1, Error::Denied);
                for answer in answers {
                    partial |= answer.gap.is_some();
                    save(&mut tx, &job, &plan.windows[n], &obs, &answer, &spec).await?;
                }
                query(include_str!("../../sql/influence.sql"))
                    .bind(&job)
                    .execute(&mut *tx)
                    .await?;
                ensure!(query("UPDATE wrk_job SET state='done',worker=NULL,expires=NULL WHERE job=$1 AND state='leased'
                    AND expires>clock_timestamp() AND eligible(job,$2)").bind(&job).bind(p.epoch)
                    .execute(&mut *tx).await?.rows_affected()==1, Error::Denied);
            }
            query("UPDATE wrk_run SET state=$2 WHERE run=$1")
                .bind(&run)
                .bind(if partial { "partial" } else { "complete" })
                .execute(&mut *tx)
                .await?;
            query("INSERT INTO wrk_event(eid,rev,snap,run,kind,epoch,proof) VALUES(uuidv7()::text,$1,$2,$3,'run.updated',$4,$5)")
                .bind(&a.rev).bind(&a.snap).bind(&run).bind(p.epoch).bind(digest(&scope)).execute(&mut *tx).await?;
        }
        p.check()?;
        section.check()?;
        tx.commit().await?;
        p.check()?;
        Ok(run)
    }
    pub async fn outcome(
        &self,
        db: &mut PgConnection,
        run: &str,
        grants: &[PixelGrant],
    ) -> Result<Value> {
        let revisions: Vec<String> = query_scalar(
            "SELECT DISTINCT s.rev::text FROM wrk_run r JOIN wrk_job j USING(run)
             JOIN wrk_input i ON i.job=j.job JOIN lib_snapshot s ON s.snap=i.snap
             WHERE r.run=$1 AND r.actor=$2",
        )
        .bind(run)
        .bind(&self.permit.source)
        .fetch_all(&mut *db)
        .await?;
        let section = self.authorize_reads(db, revisions).await?;
        let mut tx = db.begin().await?;
        query("SELECT guard($1)")
            .bind(self.permit.epoch)
            .execute(&mut *tx)
            .await?;
        let answer = self.restore(&mut tx, run, &section, grants).await?;
        self.permit.check()?;
        section.check()?;
        tx.commit().await?;
        self.permit.check()?;
        Ok(answer)
    }

    async fn restore(
        &self,
        db: &mut PgConnection,
        run: &str,
        section: &ReadSection,
        grants: &[PixelGrant],
    ) -> Result<Value> {
        let (scope,state,proof):(Value,String,Vec<u8>)=sqlx::query_as(
            "SELECT scope,state,plan_sha::bytea FROM wrk_run WHERE run=$1 AND actor=$2 AND state IN ('complete','partial')
             AND EXISTS(SELECT FROM lib_handler h WHERE h.spec=wrk_run.profile AND h.status<>'disabled')
             AND readable(snap,run) AND NOT EXISTS(SELECT FROM invalid_output i WHERE i.snap=wrk_run.snap AND i.node='*')")
            .bind(run).bind(&self.permit.source).fetch_optional(&mut *db).await?.context(Error::Denied)?;
        ensure!(proof == digest(&scope), Error::Corrupt);
        let plan: Plan = serde_json::from_value(scope["plan"].clone())?;
        let mut windows = Vec::new();
        for (n, w) in plan.windows.iter().enumerate() {
            let job = format!("{run}-{n}");
            let (_, obs) = self.packet(db, &plan, w, section, grants).await?;
            let valid: bool = query_scalar(
                "SELECT work_sha=$2 AND readable(snap,job) FROM wrk_job WHERE job=$1 AND state='done'",
            )
            .bind(&job)
            .bind(digest(&json!([job, obs])))
            .fetch_one(&mut *db)
            .await?;
            ensure!(valid, Error::Denied);
            let outcomes:Vec<Value>=query_scalar("SELECT jsonb_build_object('item',o.item,'id',coalesce(c.id::text,o.job||'/'||o.item),
                'status',o.state,'reason',o.reason,'proposal',c.payload,'verification',v.decision,
                'proof',encode(o.proof,'hex')) FROM wrk_outcome o JOIN wrk_input i USING(job,item)
                LEFT JOIN wrk_candidate c USING(job,item) LEFT JOIN wrk_verdict v ON v.candidate=c.id
                WHERE o.job=$1 AND readable(i.snap,coalesce(c.id,o.job)) ORDER BY o.item")
                .bind(&job).fetch_all(&mut *db).await?;
            ensure!(outcomes.len() == w.targets.len(), Error::Denied);
            windows.push(json!({"job":job,"observations":obs,"outcomes":outcomes}));
        }
        Ok(json!({"run":run,"state":state,"scope":scope,"windows":windows}))
    }
}

async fn save(
    db: &mut PgConnection,
    job: &str,
    w: &Window,
    obs: &Value,
    answer: &Answer,
    spec: &Value,
) -> Result<()> {
    let item = &answer.item;
    let proof = digest(&json!([answer, obs, spec]));
    query("INSERT INTO wrk_outcome(job,item,state,reason,proof) VALUES($1,$2,$3,$4,$5)")
        .bind(job)
        .bind(item)
        .bind(if answer.gap.is_some() {
            "gap"
        } else {
            "candidate"
        })
        .bind(&answer.gap)
        .bind(&proof)
        .execute(&mut *db)
        .await?;
    if let Some(proposal) = &answer.proposal {
        let id = hash(json!([job, item]).to_string());
        query("INSERT INTO wrk_candidate VALUES($1,$2,$3,$4,$5,NULL)")
            .bind(&id)
            .bind(job)
            .bind(item)
            .bind(proposal)
            .bind(digest(spec))
            .execute(&mut *db)
            .await?;
        for (i, role) in w
            .inputs()
            .filter(|(i, r)| *r == "context" || &i.item == item)
        {
            query("INSERT INTO wrk_evidence VALUES($1,$2,$3,$4,$5)")
                .bind(&id)
                .bind(job)
                .bind(&i.item)
                .bind(role)
                .bind(digest(&obs[&i.item]))
                .execute(&mut *db)
                .await?;
        }
        // A second arithmetic check can flag inconsistencies. It never
        // confirms the reader or treats a formula cache as a calculation.
        let raw = &obs[item]["value"]["lexeme"];
        let decision = if let (Some(s), Some(d)) = (raw.as_str(), proposal["decimal"].as_str())
            && let (Some(x), Some(y)) = (scaled(s), scaled(d))
            && x != y
        {
            "disputed"
        } else {
            "unresolved"
        };
        query(
            "INSERT INTO wrk_verdict(id,candidate,reviewer,method,lineage,proof,decision)
            VALUES(uuidv7()::text,$1,'fixed-point', $2,$3,$4,$5)",
        )
        .bind(id)
        .bind(sha("fixed-point/1"))
        .bind(digest(obs))
        .bind(proof)
        .bind(decision)
        .execute(db)
        .await?;
    }
    Ok(())
}
fn scaled(value: &str) -> Option<i128> {
    let s = value.trim().replace(',', ".");
    let (a, b) = s.split_once('.').unwrap_or((&s, ""));
    let units = a.parse::<i128>().ok()?.checked_mul(1_000_000_000)?;
    if b.len() > 9 || !b.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let fraction = format!("{b:0<9}").parse::<i128>().ok()?;
    units.checked_add(if a.starts_with('-') {
        -fraction
    } else {
        fraction
    })
}

#[cfg(test)]
mod tests {
    use super::scaled;

    #[test]
    fn scaled_rejects_sign_in_fraction() {
        assert_eq!(scaled("1.-5"), None);
        assert_eq!(scaled("1.+5"), None);
        assert_eq!(scaled("1.5"), Some(1_500_000_000));
        assert_eq!(scaled("-1,25"), Some(-1_250_000_000));
    }
}
