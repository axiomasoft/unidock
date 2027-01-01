use super::{PgConnection, Result, pg};

#[derive(Debug)]
pub(super) struct PendingFault {
    pub(super) rev: String,
    pub(super) reason: String,
    pub(super) id: String,
    pub(super) reader: serde_json::Value,
    pub(super) start: Frontier,
}

pub(super) enum Outcome {
    Progress,
    Deferred,
    Closed,
}

#[derive(Clone, Copy, Debug)]
pub(super) struct Frontier {
    generation: i64,
    blocks: i64,
}

impl Frontier {
    pub(super) async fn capture(db: &mut PgConnection, rev: &str, generation: i64) -> Result<Self> {
        Ok(Self {
            generation,
            blocks: committed(db, rev).await?,
        })
    }

    pub(super) async fn advanced(&self, db: &mut PgConnection, rev: &str) -> Result<bool> {
        Ok(committed(db, rev).await? > self.blocks)
    }
}

async fn committed(db: &mut PgConnection, rev: &str) -> Result<i64> {
    Ok(sqlx::query_scalar(
        "SELECT count(*) FROM fs.lib_snapshot s JOIN fs.lib_block b USING (snap)
         WHERE s.rev = $1 AND s.state = 'building'",
    )
    .bind(rev)
    .fetch_one(db)
    .await?)
}

impl PendingFault {
    pub(super) async fn record(&self, db: &mut PgConnection) -> Result<Outcome> {
        // Replay the comparison on reconnect too. A lost reply must not turn a
        // committed prefix into a terminal failure. Integrity errors take priority.
        if !matches!(self.reason.as_str(), "CursorConflict" | "Corrupt")
            && self.start.advanced(db, &self.rev).await?
        {
            return Ok(Outcome::Progress);
        }
        let deferred = pg::queue::defer_read(
            db,
            &self.rev,
            &self.reason,
            &self.reader,
            &self.id,
            self.start.generation,
        )
        .await?;
        Ok(if deferred {
            Outcome::Deferred
        } else {
            Outcome::Closed
        })
    }
}
