//! Receipt-scoped OCR derivatives. A page is the immutable structural record.
//! Only the newest pending attempt may publish, and a committed reply is final.
use crate::*;
use anyhow::Context;
use unidock_core::{Permit, PolicyGate};

const METHOD_BUDGET: i64 = 256 << 20;

pub struct Page {
    pub command: HostCommand,
    pub item: Value,
    source: String,
    doc: String,
    rev: String,
    snap: String,
    reference: String,
    epoch: i64,
    watermark: String,
}

pub struct Attempt {
    method: Vec<u8>,
    number: i64,
    pub token: String,
}

pub struct Stored {
    pub metadata: Value,
    pub reply: Option<Vec<u8>>,
}

impl Page {
    pub async fn open(
        db: &mut PgConnection,
        policy: &dyn PolicyGate,
        snap: &str,
        page: usize,
        action: &str,
    ) -> Result<(Self, Permit)> {
        ensure!(id(snap) && page > 0, Error::BadSchema);
        let (space, rev, part): (String, String, String) = sqlx::query_as(
            "SELECT g.space::text,s.rev::text,p.part::text FROM lib_gate g
             CROSS JOIN lib_snapshot s JOIN lib_part p USING(snap)
             WHERE s.snap=$1 AND s.state IN ('sealed','superseded')
               AND p.ordinal=$2 AND p.locator->>'format'='pdf'
               AND p.reason='pdf_structure_only' AND p.acl='acl'
               AND path_ok(s.rev) AND readable(s.snap)",
        )
        .bind(snap)
        .bind(i64::try_from(page - 1)?)
        .fetch_optional(&mut *db)
        .await?
        .context(Error::Denied)?;
        let (source, command, accepted) = binding(db, &rev).await?;
        let p = policy.require(&command, action)?;
        ensure!(
            source == p.source && p.denied_anchors.is_empty(),
            Error::Denied
        );
        let reference = anchor(&part, 1);
        let req = HostRead {
            receipt: ReadReceipt {
                state: "accepted".into(),
                doc: accepted.doc.clone(),
                rev: rev.clone(),
                request_sha: accepted.request_sha,
                replica_alive: true,
            },
            query: ReadQuery::Address(Address {
                v: 1,
                rev: rev.clone(),
                space,
                snap: snap.to_owned(),
                anchor: reference.clone(),
                part,
                selector: ReadSelector::Record(RecordSelector {
                    kind: "record".into(),
                    path: ["1".into()],
                }),
            }),
        };
        req.validate()?;
        let item = host_read::read(db, &p, &command, &req, false).await?["item"].take();
        ensure!(item["value"]["page"] == page, Error::Corrupt);
        Ok((
            Self {
                source,
                command,
                item,
                doc: accepted.doc,
                rev,
                snap: snap.to_owned(),
                reference,
                epoch: p.epoch,
                watermark: p.watermark.clone(),
            },
            p,
        ))
    }

    pub fn check(&self, p: &Permit) -> Result<()> {
        ensure!(
            p.epoch == self.epoch
                && p.watermark == self.watermark
                && p.source == self.source
                && p.denied_anchors.is_empty(),
            Error::Denied
        );
        p.check()
    }

    async fn guard(&self, tx: &mut PgConnection, p: &Permit, write: bool) -> Result<()> {
        self.check(p)?;
        gate::lock_global_shared(tx).await?;
        if write {
            gate::lock_doc_exclusive(tx, &self.source, &self.doc).await?;
        }
        query("SELECT guard($1)")
            .bind(p.epoch)
            .execute(&mut *tx)
            .await?;
        ensure!(
            resolve(tx, &self.command, &self.rev, p).await? == self.doc,
            Error::Denied
        );
        let allowed: bool = query_scalar(
            "SELECT EXISTS(SELECT FROM lib_snapshot s WHERE s.snap=$1 AND s.rev=$2
              AND s.state IN ('sealed','superseded') AND readable(s.snap)
              AND NOT EXISTS(SELECT FROM lib_part WHERE snap=$1 AND acl<>'acl'))",
        )
        .bind(&self.snap)
        .bind(&self.rev)
        .fetch_one(tx)
        .await?;
        ensure!(allowed, Error::Denied);
        self.check(p)
    }

    /// The transaction ends before opening an original or contacting a worker.
    pub async fn begin(
        &self,
        db: &mut PgConnection,
        p: &Permit,
        method: &str,
    ) -> Result<Option<Attempt>> {
        let method = hex::decode(method)?;
        let mut tx = db.begin().await?;
        self.guard(&mut tx, p, true).await?;
        let attempt: Option<i64> = query_scalar(
            "INSERT INTO lib_ocr_page(snap,ref,method,state,attempt)
             VALUES($1,$2,$3,'pending',1)
             ON CONFLICT(snap,ref,method) DO UPDATE
             SET state='pending',reason=NULL,attempt=lib_ocr_page.attempt+1
             WHERE lib_ocr_page.state<>'done' RETURNING attempt",
        )
        .bind(&self.snap)
        .bind(&self.reference)
        .bind(&method)
        .fetch_optional(&mut *tx)
        .await?;
        let result = if let Some(number) = attempt {
            let token: String = query_scalar(
                "SELECT object_id::text FROM lib_replica WHERE sha=$1 AND state='held' ORDER BY object_id LIMIT 1",
            )
            .bind(hex::decode(&self.command.sha)?)
            .fetch_one(&mut *tx).await?;
            Some(Attempt {
                method,
                number,
                token,
            })
        } else {
            None
        };
        self.check(p)?;
        tx.commit().await?;
        Ok(result)
    }

    pub async fn finish(
        &self,
        db: &mut PgConnection,
        p: &Permit,
        attempt: Attempt,
        reason: &str,
        reply: Option<&[u8]>,
    ) -> Result<()> {
        let mut tx = db.begin().await?;
        self.guard(&mut tx, p, true).await?;
        let used: i64 = query_scalar(
            "SELECT coalesce(sum(octet_length(reply)),0)::bigint FROM lib_ocr_page WHERE snap=$1 AND method=$2",
        ).bind(&self.snap).bind(&attempt.method).fetch_one(&mut *tx).await?;
        let (reason, reply) = if used + i64::try_from(reply.map_or(0, <[u8]>::len))? > METHOD_BUDGET
        {
            ("ocr_budget", None)
        } else {
            (reason, reply)
        };
        let changed = query(
            "UPDATE lib_ocr_page SET state=$5, reason=$6, reply=$7, proof=sha256($7)
             WHERE snap=$1 AND ref=$2 AND method=$3 AND attempt=$4 AND state='pending'",
        )
        .bind(&self.snap)
        .bind(&self.reference)
        .bind(&attempt.method)
        .bind(attempt.number)
        .bind(if reply.is_some() {
            "done"
        } else {
            "unavailable"
        })
        .bind(reason)
        .bind(reply)
        .execute(&mut *tx)
        .await?;
        ensure!(changed.rows_affected() == 1, Error::Conflict);
        self.check(p)?;
        tx.commit().await?;
        Ok(())
    }

    pub async fn list(&self, db: &mut PgConnection, p: &Permit) -> Result<Vec<Value>> {
        let mut tx = db.begin().await?;
        self.guard(&mut tx, p, false).await?;
        let rows = query_scalar(
            "SELECT jsonb_build_object('method',encode(method,'hex'),'state',state,
                  'reason',reason,'sha256',encode(proof,'hex'),'attempt',attempt)
             FROM lib_ocr_page WHERE snap=$1 AND ref=$2 ORDER BY method LIMIT 129",
        )
        .bind(&self.snap)
        .bind(&self.reference)
        .fetch_all(&mut *tx)
        .await?;
        ensure!(rows.len() <= 128, Error::Limit);
        self.check(p)?;
        tx.commit().await?;
        Ok(rows)
    }

    pub async fn load(&self, db: &mut PgConnection, p: &Permit, method: &str) -> Result<Stored> {
        let mut tx = db.begin().await?;
        self.guard(&mut tx, p, false).await?;
        let (metadata, reply): (Value, Option<Vec<u8>>) = sqlx::query_as(
            "SELECT jsonb_build_object('method',encode(method,'hex'),'state',state,
                  'reason',reason,'sha256',encode(proof,'hex'),'attempt',attempt),reply
             FROM lib_ocr_page WHERE snap=$1 AND ref=$2 AND method=$3",
        )
        .bind(&self.snap)
        .bind(&self.reference)
        .bind(hex::decode(method)?)
        .fetch_optional(&mut *tx)
        .await?
        .context(Error::Denied)?;
        ensure!(
            (metadata["state"] == "done") == reply.is_some(),
            Error::Corrupt
        );
        if let Some(raw) = &reply {
            ensure!(metadata["sha256"] == hash(raw), Error::Corrupt);
        }
        self.check(p)?;
        tx.commit().await?;
        Ok(Stored { metadata, reply })
    }
}
