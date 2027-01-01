//! Bounded exponential backoff and SQLx error classification for queue revisions.
//! Prevents a single denied or document-scoped failing revision from causing head-of-line blocking.

use anyhow::Result;
use sqlx::PgConnection;
use std::borrow::Cow;
use std::collections::HashMap;
use std::time::{Duration, Instant};
use unidock_model::Error;
use unidock_pg as pg;

const DEFAULT_MAX_ENTRIES: usize = 1024;
const BACKOFF_SCHEDULE_S: [u64; 4] = [5, 15, 60, 300];

mod progress;
use progress::{AttemptStart, Outcome, PendingFault};

#[derive(Debug)]
pub struct QueueBackoff {
    pending: Option<PendingFault>,
    entries: HashMap<String, (u32, Instant)>,
    max_entries: usize,
}

impl Default for QueueBackoff {
    fn default() -> Self {
        Self::new(DEFAULT_MAX_ENTRIES)
    }
}

impl QueueBackoff {
    pub fn new(max_entries: usize) -> Self {
        Self {
            pending: None,
            entries: HashMap::new(),
            max_entries: max_entries.max(1),
        }
    }

    // Only one build runs at a time. Never start another before recording its
    // predecessor's failure, even if the previous COMMIT reply was lost.
    async fn flush(&mut self, db: &mut PgConnection, now: Instant) -> Result<bool> {
        let Some(fault) = &self.pending else {
            return Ok(false);
        };
        let outcome = fault.record(db).await.map_err(|err| {
            let tag = sqlx_error(&err)
                .map(sqlstate_tag)
                .unwrap_or(Cow::Borrowed("unknown"));
            let msg = format!(
                "queue rev={} fault={} persist={tag}",
                fault.rev, fault.reason
            );
            eprintln!("{msg}");
            err.context(msg)
        })?;
        let rev = fault.rev.clone();
        self.pending = None;
        match outcome {
            Outcome::Deferred => self.record_deferred(rev, now),
            Outcome::Closed => self.clear(&rev),
            Outcome::Progress => {
                self.schedule(rev, Instant::now(), 0);
                return Ok(true);
            }
        }
        Ok(false)
    }

    async fn persist(
        &mut self,
        db: &mut PgConnection,
        rev: &str,
        reason: &str,
        worker: &unidock_io::Worker,
        now: Instant,
        start: AttemptStart,
    ) -> Result<bool> {
        self.pending = Some(PendingFault {
            start,
            rev: rev.into(),
            reason: reason.into(),
            id: unidock_io::nonce()?,
            reader: crate::reader_spec(worker)?,
        });
        self.flush(db, now).await
    }

    fn active_revisions(&self, now: Instant) -> impl Iterator<Item = &String> {
        self.entries
            .iter()
            .filter(move |(_, (_, until))| *until > now)
            .map(|(rev, _)| rev)
    }

    pub fn active_skips(&self, now: Instant) -> Vec<String> {
        self.active_revisions(now).cloned().collect()
    }

    pub fn active_count(&self, now: Instant) -> usize {
        self.active_revisions(now).count()
    }

    pub fn is_deferred(&self, rev: &str, now: Instant) -> bool {
        self.entries.get(rev).is_some_and(|(_, until)| *until > now)
    }

    pub fn record_deferred(&mut self, rev: String, now: Instant) {
        let prev = self.entries.get(&rev).map_or(0, |(count, _)| *count);
        self.schedule(rev, now, prev.saturating_add(1));
    }

    fn schedule(&mut self, rev: String, now: Instant, next: u32) {
        if !self.entries.contains_key(&rev)
            && self.entries.len() >= self.max_entries
            && let Some(oldest_key) = self
                .entries
                .iter()
                .min_by_key(|(_, (_, until))| *until)
                .map(|(k, _)| k.clone())
        {
            self.entries.remove(&oldest_key);
        }
        let idx = (next.saturating_sub(1) as usize).min(BACKOFF_SCHEDULE_S.len() - 1);
        let delay = Duration::from_secs(BACKOFF_SCHEDULE_S[idx]);
        self.entries.insert(rev, (next, now + delay));
    }

    pub fn clear(&mut self, rev: &str) {
        self.entries.remove(rev);
    }
}

pub fn sqlx_error(e: &anyhow::Error) -> Option<&sqlx::Error> {
    e.chain().find_map(|c| c.downcast_ref::<sqlx::Error>())
}

pub fn is_shared_db_error(err: &sqlx::Error) -> bool {
    match err {
        sqlx::Error::Io(_)
        | sqlx::Error::Tls(_)
        | sqlx::Error::PoolTimedOut
        | sqlx::Error::PoolClosed
        | sqlx::Error::WorkerCrashed => true,
        sqlx::Error::Database(db) => matches!(
            db.code().as_deref(),
            Some(code)
                if code.starts_with("08")
                    || code.starts_with("53")
                    || code.starts_with("57")
                    || code.starts_with("58")
                    || code.starts_with("40")
                    || matches!(code, "55P03" | "25006" | "25P02")
        ),
        _ => false,
    }
}

pub fn sqlstate_tag(err: &sqlx::Error) -> Cow<'_, str> {
    match err {
        sqlx::Error::Database(db) => match db.code() {
            Some(code) if code.len() == 5 && code.bytes().all(|b| b.is_ascii_alphanumeric()) => {
                code
            }
            _ => Cow::Borrowed("db_unknown"),
        },
        sqlx::Error::RowNotFound => Cow::Borrowed("row_not_found"),
        sqlx::Error::Io(_) => Cow::Borrowed("io"),
        sqlx::Error::PoolTimedOut => Cow::Borrowed("pool_timeout"),
        sqlx::Error::PoolClosed => Cow::Borrowed("pool_closed"),
        sqlx::Error::WorkerCrashed => Cow::Borrowed("worker_crashed"),
        sqlx::Error::Tls(_) => Cow::Borrowed("tls"),
        _ => Cow::Borrowed("unknown"),
    }
}

fn shared_failure(cause: Option<Error>) -> bool {
    matches!(
        cause,
        Some(
            Error::Policy
                | Error::Worker
                | Error::Journal
                | Error::Database
                | Error::Writer
                | Error::CapacityExhausted
                | Error::Configuration
                | Error::Migrations
                | Error::Offline
                | Error::Originals
                | Error::Binding
                | Error::UnknownCommit
        )
    )
}

/// Processes at most one pending revision using `run_build`.
/// Shared between the service drain loop and PostgreSQL integration tests.
pub async fn drain_one_with(
    db: &mut PgConnection,
    backoff: &mut QueueBackoff,
    worker: &unidock_io::Worker,
    reader_attempts: u8,
    now: Instant,
    mut run_build: impl AsyncFnMut(&mut PgConnection, &str) -> Result<()>,
) -> Result<bool> {
    if backoff.flush(db, now).await? {
        return Ok(true);
    }
    let skips = backoff.active_skips(now);
    let Some((rev, generation)) = pg::queue::next_attempt(db, &skips).await? else {
        return Ok(false);
    };
    let start = AttemptStart::capture(db, &rev, generation).await?;
    for attempt in 1..=reader_attempts {
        pg::queue::recover(db).await?;
        match run_build(db, &rev).await {
            Ok(()) => {
                backoff.clear(&rev);
                break;
            }
            Err(e) => {
                let cause = Error::from_anyhow(&e);
                if cause == Some(Error::Denied) {
                    if pg::revocation::abort_revoked(db, &rev).await? {
                        backoff.clear(&rev);
                    } else {
                        backoff.record_deferred(rev, now);
                    }
                    return Err(e);
                }
                if let Some(sql_err) = sqlx_error(&e) {
                    let document_fault = !is_shared_db_error(sql_err);
                    if document_fault
                        && backoff
                            .persist(db, &rev, &sqlstate_tag(sql_err), worker, now, start)
                            .await?
                    {
                        return Ok(true);
                    }
                    eprintln!(
                        "queue db_error rev={rev} sqlstate={} document_fault={document_fault}",
                        sqlstate_tag(sql_err)
                    );
                    return Err(e);
                }
                if cause == Some(Error::Overloaded) {
                    if start.advanced(db, &rev).await? {
                        backoff.schedule(rev, Instant::now(), 0);
                        return Ok(true);
                    }
                    backoff.record_deferred(rev, Instant::now());
                    return Err(e);
                }
                if shared_failure(cause) {
                    return Err(e);
                }
                let reason = match cause {
                    Some(Error::CursorConflict) => "CursorConflict",
                    Some(Error::Corrupt) => "Corrupt",
                    _ if attempt < reader_attempts && !start.advanced(db, &rev).await? => {
                        continue;
                    }
                    _ => "reader_failed",
                };
                if backoff
                    .persist(db, &rev, reason, worker, now, start)
                    .await?
                {
                    return Ok(true);
                }
                return Err(e.context(Error::Incomplete));
            }
        }
    }
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use sqlx::error::{DatabaseError, ErrorKind};
    use std::fmt;

    #[derive(Debug)]
    struct FakeDbError {
        code: Option<String>,
        message: String,
    }

    impl fmt::Display for FakeDbError {
        fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
            f.write_str(&self.message)
        }
    }

    impl std::error::Error for FakeDbError {}

    impl DatabaseError for FakeDbError {
        fn message(&self) -> &str {
            &self.message
        }
        fn code(&self) -> Option<Cow<'_, str>> {
            self.code.as_deref().map(Cow::Borrowed)
        }
        fn kind(&self) -> ErrorKind {
            ErrorKind::Other
        }
        fn as_error(&self) -> &(dyn std::error::Error + Send + Sync + 'static) {
            self
        }
        fn as_error_mut(&mut self) -> &mut (dyn std::error::Error + Send + Sync + 'static) {
            self
        }
        fn into_error(self: Box<Self>) -> Box<dyn std::error::Error + Send + Sync + 'static> {
            self
        }
    }

    fn fake_db_err(code: Option<&str>, message: &str) -> sqlx::Error {
        sqlx::Error::Database(Box::new(FakeDbError {
            code: code.map(str::to_owned),
            message: message.to_owned(),
        }))
    }

    #[test]
    fn backoff_escalates_expires_and_clears() {
        let mut backoff = QueueBackoff::new(4);
        let t0 = Instant::now();

        backoff.record_deferred("r1".into(), t0);
        assert_eq!(backoff.active_skips(t0), vec!["r1".to_owned()]);
        assert_eq!(backoff.active_count(t0), 1);
        assert_eq!(
            backoff.active_skips(t0 + Duration::from_secs(4)),
            vec!["r1".to_owned()]
        );
        assert!(backoff.active_skips(t0 + Duration::from_secs(5)).is_empty());
        assert_eq!(backoff.active_count(t0 + Duration::from_secs(5)), 0);

        backoff.record_deferred("r2".into(), t0);
        backoff.record_deferred("r2".into(), t0);
        backoff.record_deferred("r2".into(), t0);
        backoff.record_deferred("r2".into(), t0);
        backoff.record_deferred("r2".into(), t0);
        // Capped at 300s.
        assert_eq!(
            backoff.active_skips(t0 + Duration::from_secs(299)),
            vec!["r2".to_owned()]
        );
        assert!(
            backoff
                .active_skips(t0 + Duration::from_secs(300))
                .is_empty()
        );

        // Use t1 = t0 + 300s because r2 stays retained (expired) and is still active at t0.
        let t1 = t0 + Duration::from_secs(300);
        backoff.record_deferred("r3".into(), t1);
        assert!(backoff.is_deferred("r3", t1));
        backoff.clear("r3");
        assert!(backoff.active_skips(t1).is_empty());
    }

    #[test]
    fn backoff_escalates_after_expiry_through_active_skips() {
        let mut backoff = QueueBackoff::new(4);
        let mut t = Instant::now();

        for expected_delay in BACKOFF_SCHEDULE_S {
            backoff.record_deferred("r1".into(), t);
            assert!(backoff.is_deferred("r1", t));
            assert_eq!(
                backoff.active_skips(t + Duration::from_secs(expected_delay - 1)),
                vec!["r1".to_owned()]
            );
            t += Duration::from_secs(expected_delay);
            assert!(backoff.active_skips(t).is_empty());
            assert!(!backoff.is_deferred("r1", t));
        }

        // Remains capped at 300s after subsequent expiries.
        backoff.record_deferred("r1".into(), t);
        assert_eq!(
            backoff.active_skips(t + Duration::from_secs(299)),
            vec!["r1".to_owned()]
        );
        assert!(
            backoff
                .active_skips(t + Duration::from_secs(300))
                .is_empty()
        );
    }

    #[test]
    fn backoff_evicts_earliest_when_at_capacity() {
        let mut backoff = QueueBackoff::new(2);
        let t0 = Instant::now();

        backoff.record_deferred("r1".into(), t0);
        backoff.record_deferred("r2".into(), t0 + Duration::from_secs(2));
        backoff.record_deferred("r3".into(), t0 + Duration::from_secs(3));

        let mut active = backoff.active_skips(t0 + Duration::from_secs(3));
        active.sort();
        assert_eq!(active, vec!["r2".to_owned(), "r3".to_owned()]);
    }

    #[test]
    fn sqlx_error_classification_and_safe_sqlstate_tag() {
        let io_err = sqlx::Error::Io(std::io::Error::new(
            std::io::ErrorKind::BrokenPipe,
            "secret-io-detail",
        ));
        assert!(is_shared_db_error(&io_err));
        assert_eq!(sqlstate_tag(&io_err), "io");

        assert!(is_shared_db_error(&sqlx::Error::PoolTimedOut));
        assert_eq!(sqlstate_tag(&sqlx::Error::PoolTimedOut), "pool_timeout");

        assert!(is_shared_db_error(&sqlx::Error::PoolClosed));
        assert_eq!(sqlstate_tag(&sqlx::Error::PoolClosed), "pool_closed");

        assert!(is_shared_db_error(&sqlx::Error::WorkerCrashed));
        assert_eq!(sqlstate_tag(&sqlx::Error::WorkerCrashed), "worker_crashed");

        let tls_err = sqlx::Error::Tls("secret-tls-detail".into());
        assert!(is_shared_db_error(&tls_err));
        assert_eq!(sqlstate_tag(&tls_err), "tls");

        assert!(!is_shared_db_error(&sqlx::Error::RowNotFound));
        assert_eq!(sqlstate_tag(&sqlx::Error::RowNotFound), "row_not_found");

        for code in [
            "08000", "08006", "57P01", "57P02", "57P03", "53300", "53100", "53200", "57014",
            "58030", "40001", "40P01", "55P03",
        ] {
            let err = fake_db_err(Some(code), "sensitive-db-message");
            assert!(is_shared_db_error(&err), "expected shared for {code}");
            let tag = sqlstate_tag(&err);
            assert_eq!(tag, code);
            assert!(!tag.contains("sensitive"));
        }

        for code in ["22P05", "22003", "23505", "P0001"] {
            let err = fake_db_err(Some(code), "sensitive-db-message");
            assert!(!is_shared_db_error(&err), "expected per-doc for {code}");
            let tag = sqlstate_tag(&err);
            assert_eq!(tag, code);
            assert!(!tag.contains("sensitive"));
        }

        for bad_code in [None, Some("22P0"), Some("22P055"), Some("bad!\n")] {
            let err = fake_db_err(bad_code, "sensitive-db-message");
            assert!(!is_shared_db_error(&err));
            assert_eq!(sqlstate_tag(&err), "db_unknown");
        }

        let wrapped = anyhow::Error::new(fake_db_err(Some("22P05"), "secret-payload"))
            .context("outer context");
        let found = sqlx_error(&wrapped).expect("wrapped sqlx error");
        assert_eq!(sqlstate_tag(found), "22P05");
        assert!(!sqlstate_tag(found).contains("secret"));
    }
}
