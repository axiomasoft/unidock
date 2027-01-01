#[cfg(feature = "ocr-trial")]
mod ocr;
#[path = "service/pressure.rs"]
pub mod pressure;
#[path = "service/progress.rs"]
pub mod progress;
pub mod queue_guard;
use anyhow::{Context, Result, ensure};
use serde_json::Value;
#[cfg(feature = "ocr-trial")]
use serde_json::json;
use sqlx::{Connection, PgConnection};
use unidock_core::build::{
    BlockCompressor, PartLease, ReaderDriver, ReaderStream, RecordValidator, SnapshotStore,
    build_snapshot,
};
use unidock_core::{PolicyGate, Probe};
use unidock_io::{Files, Session, Worker, policy_client::Policy};
use unidock_model::*;
use unidock_pg::{Cut, blocks::*};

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

struct WorkerStream(Session);

impl ReaderStream for WorkerStream {
    fn begin(&mut self, bytes: &[u8], snap: Option<&str>) -> Result<()> {
        self.0.begin(bytes, snap)
    }
    fn receive(&mut self) -> Result<Value> {
        self.0.receive()
    }
    fn body(&mut self) -> Result<Value> {
        Ok(self.0.body()?.clone())
    }
    fn resume(&mut self, layer: &str) -> Result<()> {
        self.0.resume(layer)
    }
    fn lease(&mut self, snap: &str, sha: &str, part: &str, fence: i64) -> Result<()> {
        self.0.lease(snap, sha, part, fence)
    }
    fn ack(&mut self, part: &str, n: i32) -> Result<()> {
        self.0.ack(part, n)
    }
    fn finish(&mut self) -> Result<()> {
        self.0.finish()
    }
}

struct WorkerDriver<'a>(&'a Worker);

impl ReaderDriver for WorkerDriver<'_> {
    type Stream = WorkerStream;
    fn ready(&self) -> Result<Value> {
        self.0.ready()
    }
    fn probe(&self, bytes: &[u8]) -> Result<Value> {
        self.0.probe(bytes)
    }
    fn start(&self) -> Result<Self::Stream> {
        Ok(WorkerStream(self.0.start()?))
    }
}

struct PgStore<'a> {
    db: &'a mut PgConnection,
    active_lease: Option<Lease>,
    attempt: &'a mut Option<(String, i64)>,
}

impl SnapshotStore for PgStore<'_> {
    async fn start(
        &mut self,
        c: &HostCommand,
        r: &Accepted,
        permit: &unidock_core::Permit,
        spec: &Value,
    ) -> Result<(String, String)> {
        let (snap, token) = start(self.db, c, r, permit, spec).await?;
        *self.attempt = Some((snap.clone(), permit.epoch));
        Ok((snap, token))
    }
    async fn mark_replica_lost(&mut self, token: &str) -> Result<()> {
        sqlx::query("UPDATE lib_replica SET state='lost' WHERE object_id=$1 AND state='held'")
            .bind(token)
            .execute(&mut *self.db)
            .await?;
        Ok(())
    }
    async fn plan(&mut self, snap: &str, locators: &[Value], epoch: i64) -> Result<()> {
        // A new plan permit cannot extend a build permit from an older epoch.
        ensure!(
            self.attempt.as_ref().is_some_and(|(_, e)| *e == epoch),
            Error::Denied
        );
        plan(self.db, snap, locators, epoch).await
    }
    async fn claim(&mut self, epoch: i64, job_key: &str) -> Result<PartLease> {
        let lease = claim(self.db, epoch, job_key).await?;
        let out = PartLease {
            fence: lease.fence,
            done: lease.done,
        };
        self.active_lease = Some(lease);
        Ok(out)
    }
    async fn prefix(&mut self, _lease: &PartLease) -> Result<Vec<(String, Value)>> {
        let lease = self.active_lease.as_ref().context(Error::Corrupt)?;
        prefix(self.db, lease).await
    }
    async fn put_block(
        &mut self,
        _lease: &PartLease,
        n: i32,
        codec: BlockCodec,
        raw_len: usize,
        raw_sha: &[u8],
        packed: &[u8],
        packed_sha: &[u8],
        span: &Value,
        addresses: &Value,
    ) -> Result<()> {
        let lease = self.active_lease.as_ref().context(Error::Corrupt)?;
        put_encoded_with_codec(
            self.db,
            lease,
            n,
            codec,
            raw_len,
            raw_sha,
            packed,
            packed_sha,
            span,
            span,
            addresses,
            Cut::None,
        )
        .await?;
        Ok(())
    }
    async fn finish_part(
        &mut self,
        _lease: &PartLease,
        proofs: &[String],
        loc: &Value,
        gap: Option<&str>,
    ) -> Result<()> {
        let lease = self.active_lease.take().context(Error::Corrupt)?;
        finish(self.db, &lease, proofs, loc, gap).await
    }
    async fn seal(
        &mut self,
        snap: &str,
        rev: &str,
        epoch: i64,
        end: &Value,
        partial: bool,
    ) -> Result<()> {
        seal(self.db, snap, rev, epoch, end, partial).await
    }
}

struct ZstdCompressor;

impl BlockCompressor for ZstdCompressor {
    fn encode(&self, codec: BlockCodec, raw: &[u8]) -> Result<Vec<u8>> {
        encode_block(codec, raw)
    }
}

fn cell_validator() -> &'static jsonschema::Validator {
    static VALIDATOR: std::sync::OnceLock<jsonschema::Validator> = std::sync::OnceLock::new();
    VALIDATOR.get_or_init(|| {
        let schema: Value = serde_json::from_str(include_str!("../../../schemas/v1/cell.json"))
            .expect("cell schema");
        jsonschema::validator_for(&schema).expect("cell validator")
    })
}

struct CellValidator(&'static jsonschema::Validator);

impl RecordValidator for CellValidator {
    fn validate_record(&self, row: &Value) -> Result<()> {
        for (key, cell) in row["cells"].as_object().context("cells")? {
            ensure!(
                self.0.is_valid(cell)
                    && cell["cell"] == *key
                    && coordinate(key)?.1 == row["row"]
                    && row["raw"][key].is_string(),
                "cell"
            );
        }
        Ok(())
    }
}

/// Optional runtime synthesis overrides propagated from `Settings.synthesis`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct OcrBuildPolicy {
    pub enabled: Option<bool>,
    pub max_pages: Option<usize>,
    pub max_input_bytes: Option<u64>,
}

pub struct Runtime<'a> {
    pub db: &'a mut PgConnection,
    pub worker: &'a Worker,
    pub files: &'a Files,
    pub policy: &'a Policy,
}

impl Runtime<'_> {
    pub async fn build(&mut self, c: &HostCommand, r: &Accepted, partial: bool) -> Result<String> {
        self.build_with_codec(c, r, partial, BlockCodec::Json1)
            .await
    }

    pub async fn build_with_codec(
        &mut self,
        c: &HostCommand,
        r: &Accepted,
        partial: bool,
        codec: BlockCodec,
    ) -> Result<String> {
        self.build_with_options(c, r, partial, codec, OcrBuildPolicy::default())
            .await
    }

    pub async fn build_with_options(
        &mut self,
        c: &HostCommand,
        r: &Accepted,
        partial: bool,
        codec: BlockCodec,
        ocr_policy: OcrBuildPolicy,
    ) -> Result<String> {
        if let Some(max_bytes) = ocr_policy.max_input_bytes {
            c.validate_bounded(max_bytes)?;
        }
        let spec = reader_spec(self.worker)?;
        loop {
            let mut attempt = None;
            let err = match self
                .build_once(c, r, partial, codec, ocr_policy, &spec, &mut attempt)
                .await
            {
                Ok(snap) => return Ok(snap),
                Err(err) => err,
            };
            let missing = matches!(
                queue_guard::sqlx_error(&err),
                Some(sqlx::Error::RowNotFound)
            );
            let stale = matches!(queue_guard::sqlx_error(&err), Some(sqlx::Error::Database(e))
                if e.code().as_deref() == Some("P0001") && e.message() == "stale policy");
            if !missing && !stale && Error::from_anyhow(&err) != Some(Error::Denied) {
                return Err(err);
            }
            if unidock_pg::revocation::abort_revoked(self.db, &r.rev).await? {
                anyhow::bail!(Error::Denied);
            }
            let Some((snap, epoch)) = attempt else {
                return Err(err);
            };
            // The reader has exited. The next claim must fence its old lease.
            // Retry only after a real epoch advance or a job transfer.
            let permit = match self.policy.require(c, "build") {
                Ok(p) => p,
                Err(e) => {
                    if Error::from_anyhow(&e) == Some(Error::Denied) {
                        unidock_pg::revocation::abort_revoked(self.db, &r.rev).await?;
                    }
                    return Err(e);
                }
            };
            if permit.epoch < epoch || (!missing && permit.epoch == epoch) {
                return Err(err);
            }
            let mut tx = self.db.begin().await?;
            unidock_pg::gate::lock_global_exclusive(&mut tx).await?;
            ensure!(
                unidock_pg::resolve(&mut tx, c, &r.rev, &permit).await? == r.doc,
                Error::Denied
            );
            let moved = transfer_snapshot_epoch(&mut tx, permit.epoch, &snap).await?;
            if moved == 0 && permit.epoch == epoch {
                return Err(err);
            }
            permit.check()?;
            tx.commit().await?;
        }
    }

    #[allow(clippy::too_many_arguments)]
    async fn build_once(
        &mut self,
        c: &HostCommand,
        r: &Accepted,
        partial: bool,
        codec: BlockCodec,
        ocr_policy: OcrBuildPolicy,
        spec: &Value,
        attempt: &mut Option<(String, i64)>,
    ) -> Result<String> {
        let validator = CellValidator(cell_validator());
        let driver = WorkerDriver(self.worker);
        let mut store = PgStore {
            db: self.db,
            active_lease: None,
            attempt,
        };
        #[cfg(feature = "ocr-trial")]
        let mut planned_layers = Vec::new();
        let output = build_snapshot(
            &mut store,
            &driver,
            self.files,
            self.policy,
            &ZstdCompressor,
            &validator,
            c,
            r,
            spec,
            codec,
            |_catalog, _locators| {
                #[cfg(feature = "ocr-trial")]
                {
                    let max_pages = ocr::max_ocr_pages_with_policy(ocr_policy)?;
                    planned_layers = ocr::layers_with_limit(_catalog, _locators, max_pages);
                    Ok(planned_layers.clone())
                }
                #[cfg(not(feature = "ocr-trial"))]
                {
                    let _ = ocr_policy;
                    Ok(Vec::new())
                }
            },
        )
        .await?;

        #[cfg(feature = "ocr-trial")]
        let end = if planned_layers.is_empty() {
            output.end
        } else {
            ensure!(
                output.collected_pages.len() == planned_layers.len(),
                "pages"
            );
            self.derive(
                c,
                &output.snap,
                output.epoch,
                &output.bytes,
                &planned_layers,
                &output.collected_pages,
                codec,
            )
            .await?;
            json!({
                "structural_end": output.end,
                "count": output.locators.len() + planned_layers.len(),
                "inventory": output.catalog["inventory"],
                "derived": planned_layers,
                "remaining_pages": output.locators.len() - planned_layers.len()
            })
        };
        #[cfg(not(feature = "ocr-trial"))]
        let end = output.end;

        let p = self.policy.require(c, "seal")?;
        if p.epoch != output.epoch {
            ensure!(p.epoch > output.epoch, Error::Denied);
            let build = self.policy.require(c, "build")?;
            ensure!(
                build.epoch == p.epoch
                    && build.watermark == p.watermark
                    && unidock_pg::resolve(self.db, c, &r.rev, &build).await? == r.doc,
                Error::Denied
            );
        }
        p.check()?;
        seal(self.db, &output.snap, &r.rev, p.epoch, &end, partial).await?;
        Ok(output.snap)
    }
}

/// Atomically revokes `denial` in authority, appends it to `/journal/denials` under `LOCK_EX`,
/// and reconciles PostgreSQL `lib_gate` so unrelated documents never enter a fail-closed window.
pub async fn revoke_and_reconcile<F>(
    db: &mut PgConnection,
    authority_dir: &std::path::Path,
    journal_dir: &std::path::Path,
    denial: &Denial,
    apply_authority_revoke: F,
) -> Result<(i64, String)>
where
    F: FnOnce(&Denial) -> Result<()>,
{
    denial.fields()?;
    let authority = Policy::local(authority_dir.to_path_buf());
    let journal = Policy::local(journal_dir.to_path_buf());
    let mut journal_file = std::fs::OpenOptions::new()
        .append(true)
        .open(journal_dir.join("denials"))
        .context(Error::Journal)?;
    journal_file.lock().context(Error::Journal)?;

    let before_authority = authority.barrier().context(Error::Policy)?;
    let before_journal = journal.barrier().context(Error::Journal)?;
    ensure!(before_authority == before_journal, Error::Journal);

    apply_authority_revoke(denial)?;

    let entries = authority.entries().context(Error::Policy)?;
    let saved = journal.entries().context(Error::Journal)?;
    ensure!(entries.starts_with(&saved), Error::Journal);
    for entry in &entries[saved.len()..] {
        journal
            .revoke_with_lock(&mut journal_file, entry)
            .context(Error::Journal)?;
    }
    unidock_pg::revocation::reconcile(db, &entries).await?;
    drop(journal_file);
    Ok(checkpoint(&entries))
}
