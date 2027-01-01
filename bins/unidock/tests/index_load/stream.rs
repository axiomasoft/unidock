//! Coordinate an actual ingress with each captured cut. Each trial remains
//! bounded even if an old database rejects every overlapping publication.
use super::*;
use std::cell::Cell;
use std::time::Duration;
use tokio::sync::Notify;
use unidock_cli::Runtime;
use unidock_core::{Permit, PolicyGate};
use unidock_model::{Accepted, HostCommand, hash};
use unidock_pg::{Cut, connect, search::stage};

struct WriterStart<'a> {
    gate: &'a dyn PolicyGate,
    calls: Cell<usize>,
    started: Notify,
}

impl PolicyGate for WriterStart<'_> {
    fn library(&self) -> Result<Permit> {
        let calls = self.calls.get();
        self.calls.set(calls + 1);
        // First batch after the initial catalog capture commits.
        if calls == 1 {
            self.started.notify_one();
        }
        self.gate.library()
    }
    fn require(&self, c: &HostCommand, action: &str) -> Result<Permit> {
        self.gate.require(c, action)
    }
}

async fn ingest(lab: &Lab, id: usize) -> Result<Instant> {
    let mut c = support::command(id == 0);
    c.delivery_key = format!("stream-{id:04}");
    c.external.object_key = c.delivery_key.clone();
    let bytes = format!(
        "needle / запись {id}\nСводка работы подразделения {}\nИзмерение {}.{} ед.\n",
        id % 3,
        id + 10,
        id % 10
    )
    .into_bytes();
    c.bytes = bytes.len() as u64;
    c.sha = hash(&bytes);
    let response = lab
        .exchange(support::packet(&c, false), Some(bytes), Cut::None, false)
        .await?;
    ensure!(response["status"] == "ok");
    let r: Accepted = serde_json::from_value(response["data"].clone())?;
    let mut db = connect(&lab.socket, &lab.fs, "coordinator").await?;
    Runtime {
        db: &mut db,
        files: &lab.files,
        worker: &lab.worker,
        policy: &lab.gate,
    }
    .build(&c, &r, false)
    .await?;
    Ok(Instant::now())
}

async fn check(lab: &mut Lab, visible: usize, missing: usize, times: &mut Vec<u128>) -> Result<()> {
    let now = Instant::now();
    let answer = lookup(lab, "needle").await?;
    times.push(now.elapsed().as_micros());
    let mut ids = answer["hits"]
        .as_array()
        .unwrap()
        .iter()
        .map(|h| {
            assert_eq!(h["source"], "lab");
            h["title"].as_str().unwrap().to_owned()
        })
        .collect::<Vec<_>>();
    ids.sort_unstable();
    ensure!(
        ids == (1..=visible)
            .map(|id| format!("stream-{id:04}"))
            .collect::<Vec<_>>()
    );
    ensure!(answer["found"] == visible && answer["more"] == false);
    ensure!(answer["index_lag"]["heads"] == missing);
    if missing > 0 {
        ensure!(answer["unknown_remainder"] == true && answer["index_lag"]["oldest_ms"].is_u64());
    } else {
        ensure!(answer["index_lag"]["oldest_ms"] == 0);
    }
    Ok(())
}

macro_rules! publish {
    ($lab:ident, $db:ident, $staged:ident) => {
        Library {
            permit: &$lab.gate.library()?,
            policy: &$lab.gate,
        }
        .publish(&mut $db, $staged)
        .await
    };
}

#[tokio::test]
#[ignore = "OQ-02 one minute real-clock writer and indexer"]
async fn live_interval() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let mut db = connect(&lab.socket, &lab.fs, "coordinator").await?;
    for n in 0..=4 {
        ingest(&lab, n).await?;
    }
    lab.revoke().await?;
    let initial = stage(&mut db, &lab.gate).await?;
    publish!(lab, db, initial)?;
    let period = Duration::from_millis(86_400_000 / 10_000);
    let mut times = Vec::new();
    let mut peak_lag = 0;
    let mut rejected = 0;
    let start = Instant::now();
    for trial in 0..8 {
        tokio::time::sleep_until((start + period * trial).into()).await;
        let signal = WriterStart {
            gate: &lab.gate,
            calls: Cell::new(0),
            started: Notify::new(),
        };
        let id = 5 + trial as usize;
        let write = async {
            tokio::time::timeout(Duration::from_secs(10), signal.started.notified()).await?;
            ingest(&lab, id).await
        };
        let (staged, committed) = tokio::try_join!(stage(&mut db, &signal), write)?;
        if let Err(error) = publish!(lab, db, staged) {
            let stale = error
                .downcast_ref::<sqlx::Error>()
                .and_then(sqlx::Error::as_database_error)
                .is_some_and(|db| db.message() == "stale index");
            if !stale {
                return Err(error);
            }
            rejected += 1;
        }
        check(&mut lab, id - 1, 1, &mut times).await?;
        let next = stage(&mut db, &lab.gate).await?;
        publish!(lab, db, next)?;
        let lag = committed.elapsed().as_millis();
        peak_lag = peak_lag.max(lag);
        for _ in 0..2 {
            check(&mut lab, id, 0, &mut times).await?;
        }
        println!(
            "stream trial={} elapsed_ms={} visible={id} lag_ms={lag}",
            trial + 1,
            start.elapsed().as_millis()
        );
    }
    let p95_us = p95(&mut times);
    println!(
        "stream period_ms={} writes=8 revoked=1 overlapping_rejected={rejected} queries={} lookup_p95_us={p95_us} peak_lag_ms={peak_lag} target_met={}",
        period.as_millis(),
        times.len(),
        rejected == 0 && p95_us <= 200_000 && peak_lag <= 60_000
    );
    ensure!(lab.count("SELECT count(*) FROM lib_head").await? == 13 && rejected == 0);
    Ok(())
}
