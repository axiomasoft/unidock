#[cfg(feature = "ocr-trial")]
mod ocr;
use anyhow::{Context, Result, ensure};
use fasynthes_core::{OriginalStore, PolicyGate, Probe};
use fasynthes_io::{Files, Worker, policy_client::Policy};
use fasynthes_model::*;
use fasynthes_pg::{Cut, blocks::*};
use serde_json::{Value, json};
use sqlx::PgConnection;
pub fn reader_spec(worker: &Worker) -> Result<Value> {
    let descriptor = worker.ready()?;
    #[cfg(feature = "ocr-trial")]
    let descriptor = {
        let mut profile = descriptor;
        profile["ocr_layer_v1"] = json!(hash(ocr::METHOD));
        profile
    };
    Ok(descriptor)
}

pub struct Runtime<'a> {
    pub db: &'a mut PgConnection,
    pub worker: &'a Worker,
    pub files: &'a Files,
    pub policy: &'a Policy,
}
impl Runtime<'_> {
    pub async fn build(&mut self, c: &HostCommand, r: &Accepted, partial: bool) -> Result<String> {
        let spec = reader_spec(self.worker)?;
        let (snap, token) = start(self.db, c, r, &self.policy.require(c, "build")?, &spec).await?;
        let bytes = match self.files.open(&token, c) {
            Ok(bytes) => bytes,
            Err(e) => {
                sqlx::query("UPDATE replica SET state='lost' WHERE object_id=$1 AND state='held'")
                    .bind(token)
                    .execute(&mut *self.db)
                    .await?;
                return Err(e);
            }
        };
        let probe = self.worker.probe(&bytes)?;
        ensure!(probe["result"] == "supported", "probe");
        let mut session = self.worker.start()?;
        session.begin(&bytes, Some(&snap))?;
        let inv = loop {
            let msg = session.receive()?;
            if msg["op"] != "Checkpoint" {
                break msg;
            }
            session.resume(msg["layer"].as_str().context("checkpoint")?)?;
        };
        let catalog = &inv["data"];
        ensure!(
            inv["op"] == "Inventory"
                && catalog["format"] == probe["format"]
                && probe["evidence"] == hash(json!([c.sha, "supported", catalog]).to_string()),
            "inventory mismatch"
        );
        let locators = catalog["sheets"].as_array().context("sheets")?;
        let epoch = self.policy.require(c, "plan")?.epoch;
        #[cfg(feature = "ocr-trial")]
        let layers = {
            let max_pages = ocr::max_ocr_pages()?;
            ocr::layers_with_limit(catalog, locators, max_pages)
        };
        #[cfg(feature = "ocr-trial")]
        let mut pages = Vec::new();
        #[cfg(feature = "ocr-trial")]
        let planned = [locators.as_slice(), &layers].concat();
        #[cfg(not(feature = "ocr-trial"))]
        let planned = locators;
        plan(self.db, &snap, planned.as_slice(), epoch).await?;
        let schema: Value = serde_json::from_str(include_str!("../../../schemas/v1/cell.json"))?;
        let validator = jsonschema::validator_for(&schema)?;
        let mut pending = None;
        let mut parts = vec![];
        for (i, loc) in locators.iter().enumerate() {
            let part = loc["part"].as_str().context("part")?.to_owned();
            let msg = match pending.take() {
                Some(msg) => msg,
                None => session.receive()?,
            };
            ensure!(
                msg == json!({"op":"Part","part":part,"ordinal":i,"locator":loc}),
                "Part"
            );
            let lease = claim(self.db, epoch, &format!("{snap}-{part}")).await?;
            session.lease(&snap, &c.sha, &part, lease.fence)?;
            let mut proofs = vec![];
            let mut gap = None;
            let prefix = prefix(self.db, &lease).await?;
            let mut fragments = String::new();
            let mut segment = 0;
            let mut identity = None;
            let mut packets = vec![];
            loop {
                let msg = session.receive()?;
                match msg["op"].as_str() {
                    Some("Block") => {
                        let row = &session.body()?;
                        let raw = serde_json::to_vec(row)?;
                        ensure!(
                            msg["bytes"] == raw.len() && msg["sha"] == hash(&raw),
                            Error::Corrupt
                        );
                        let n = proofs.len() as i32;
                        ensure!(
                            gap.is_none() && msg["part"] == part && msg["n"] == n,
                            "block"
                        );
                        ensure!((1..=128).contains(&records(row).len()), "size");
                        for record in records(row) {
                            #[cfg(feature = "ocr-trial")]
                            if i < layers.len() {
                                ensure!(record["page"] == i + 1 && pages.len() == i, "page");
                                pages.push(record.clone());
                            }
                            if record["segment"].is_number() {
                                let pair = (&record["row"], &record["record"]);
                                let expected = identity
                                    .get_or_insert_with(|| (pair.0.clone(), pair.1.clone()));
                                ensure!(
                                    pair == (&expected.0, &expected.1) && segment < 64,
                                    "segment identity"
                                );
                                ensure!(
                                    record["segment"] == segment
                                        && record["range"][0] == fragments.len(),
                                    "segment"
                                );
                                fragments
                                    .push_str(record["fragment"].as_str().context("fragment")?);
                                ensure!(
                                    fragments.len() <= 24 << 20
                                        && record["range"][1] == fragments.len(),
                                    Error::Limit
                                );
                                segment += 1;
                                if record["last"] == true {
                                    ensure!(hash(&fragments) == record["record"], "record");
                                    let decoded: Value = serde_json::from_str(&fragments)?;
                                    ensure!(decoded["row"] == record["row"], "row");
                                    validate(&decoded, &validator)?;
                                    fragments.clear();
                                    segment = 0;
                                    identity = None;
                                }
                            } else {
                                ensure!(segment == 0, "segment");
                                validate(record, &validator)?;
                            }
                        }
                        let span = bounds(row);
                        let addresses = refs(&part, row, &span)?;
                        let p = self.policy.require(c, "put")?;
                        ensure!(p.epoch == epoch, Error::Denied);
                        let sha = hash(&raw);
                        if let Some((old, map)) = prefix.get(n as usize) {
                            ensure!(*old == sha && *map == addresses, Error::CursorConflict);
                        } else {
                            ensure!(!lease.done, Error::CursorConflict);
                            put(self.db, &lease, n, row, &span, Cut::None).await?;
                        }
                        packets.push(hash(
                            json!([
                                n,
                                "json1",
                                hash(json!([snap, part, loc]).to_string()),
                                raw.len(),
                                sha,
                                sha,
                                span,
                                hash(addresses.to_string())
                            ])
                            .to_string(),
                        ));
                        proofs.push(sha);
                        session.ack(&part, n)?;
                    }
                    Some("Gap") => {
                        ensure!(msg["part"] == part && gap.is_none(), "gap");
                        let reason = msg["reason"].as_str().context("gap")?;
                        ensure!(id(reason), "gap");
                        gap = Some(reason.to_owned());
                    }
                    _ => {
                        pending = Some(msg);
                        break;
                    }
                }
            }
            ensure!(
                segment == 0 && proofs.len() >= prefix.len(),
                Error::CursorConflict
            );
            parts.push(hash(json!([loc, proofs, gap]).to_string()));
            finish(self.db, &lease, &packets, loc, gap.as_deref()).await?;
        }
        let end = pending.context("End")?;
        ensure!(
            end["op"] == "End"
                && end["proof"] == hash(json!(parts).to_string())
                && end["inventory"] == catalog["inventory"]
                && end["count"] == locators.len()
                && end["styles"] == catalog["styles"]
                && end["strings"] == catalog["strings"],
            "End"
        );
        session.finish()?;
        #[cfg(feature = "ocr-trial")]
        let end = if layers.is_empty() {
            end
        } else {
            ensure!(pages.len() == layers.len(), "pages");
            self.derive(c, &snap, epoch, &bytes, &layers, &pages)
                .await?;
            json!({"structural_end":end,"count":planned.len(),"inventory":catalog["inventory"],
                "derived":layers,"remaining_pages":locators.len()-layers.len()})
        };
        let p = self.policy.require(c, "seal")?;
        ensure!(p.epoch == epoch, Error::Denied);
        seal(self.db, &snap, &r.rev, epoch, &end, partial).await?;
        Ok(snap)
    }
}

fn validate(row: &Value, validator: &jsonschema::Validator) -> Result<()> {
    for (key, cell) in row["cells"].as_object().context("cells")? {
        ensure!(
            validator.is_valid(cell)
                && cell["cell"] == *key
                && coordinate(key)?.1 == row["row"]
                && row["raw"][key].is_string(),
            "cell"
        );
    }
    Ok(())
}
