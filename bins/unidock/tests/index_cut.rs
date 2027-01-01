//! AUD-0015. Deliver and seal an additional document at each batch boundary.
mod support;
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::cell::{Cell, RefCell};
use std::time::Instant;
use support::{Lab, command, packet};
use unidock_cli::Runtime;
use unidock_core::{Permit, PolicyGate};
use unidock_model::{Accepted, HostCommand, hash};
use unidock_pg::{
    Cut, connect,
    search::{Library, Lookup, stage},
};

async fn add(lab: &Lab, n: usize) -> Result<()> {
    add_document(lab, n, false).await
}

async fn add_document(lab: &Lab, n: usize, slot: bool) -> Result<()> {
    let mut c = command(slot);
    c.delivery_key = format!("test-{n}");
    c.external.object_key = c.delivery_key.clone();
    let bytes = format!("example {n}\n").into_bytes();
    c.bytes = bytes.len() as u64;
    c.sha = hash(&bytes);
    let response = lab
        .exchange(packet(&c, false), Some(bytes), Cut::None, false)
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
    if n >= 10 {
        Library {
            permit: &lab.gate.library()?,
            policy: &lab.gate,
        }
        .tag(
            &mut db,
            &r.rev,
            ["group".into(), "new".into()],
            false,
            &c.delivery_key,
            true,
        )
        .await?;
    }
    Ok(())
}

struct Feed<'a> {
    lab: RefCell<&'a mut Lab>,
    calls: Cell<usize>,
}
impl PolicyGate for Feed<'_> {
    fn library(&self) -> Result<Permit> {
        let n = self.calls.get();
        self.calls.set(n + 1);
        let mut lab = self.lab.borrow_mut();
        if n > 0 {
            let writer = &mut **lab;
            std::thread::scope(|s| {
                s.spawn(move || {
                    tokio::runtime::Builder::new_current_thread()
                        .enable_all()
                        .build()?
                        .block_on(add(writer, n + 10))
                })
                .join()
                .unwrap()
            })?;
        }
        lab.gate.library()
    }
    fn require(&self, c: &HostCommand, action: &str) -> Result<Permit> {
        self.lab.borrow().gate.require(c, action)
    }
}

macro_rules! library {
    ($l:ident) => {
        Library {
            permit: &$l.gate.library()?,
            policy: &$l.gate,
        }
    };
}

async fn lookup(lab: &mut Lab) -> Result<Value> {
    let q: Lookup = serde_json::from_value(json!({"mode":"literal","term":"example","limit":50}))?;
    library!(lab).lookup(&mut lab.db, &q, None).await
}

#[tokio::test]
async fn each_batch_allows_a_real_new_head_and_catches_up_next_generation() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    for n in 1..=3 {
        add(&lab, n).await?;
    }
    let mut db = connect(&lab.socket, &lab.fs, "coordinator").await?;
    let now = Instant::now();
    let feed = Feed {
        lab: RefCell::new(&mut lab),
        calls: Cell::new(0),
    };
    let staged = stage(&mut db, &feed).await?;
    let additions = feed.calls.get() - 1;
    assert!(additions >= 3);
    add(&lab, 100).await?;
    let generation = library!(lab).publish(&mut lab.db, staged).await?;
    let elapsed = now.elapsed().as_millis();
    let result = lookup(&mut lab).await?;
    assert_eq!(result["found"], 3);
    assert_eq!(result["generation"], generation);
    assert_eq!(result["unknown_remainder"], true);
    assert_eq!(result["index_lag"]["heads"], additions + 1);
    assert!(result["index_lag"]["oldest_ms"].is_u64());
    let now = Instant::now();
    let next = stage(&mut db, &lab.gate).await?;
    library!(lab).publish(&mut lab.db, next).await?;
    let caught = lookup(&mut lab).await?;
    assert_eq!(caught["found"], 4 + additions);
    assert_eq!(caught["index_lag"]["heads"], 0);
    assert_eq!(caught["index_lag"]["oldest_ms"], 0);
    assert_eq!(lab.count("SELECT count(*) FROM srch_index_member WHERE gen=(SELECT active_index FROM lib_gate) AND entry_gen<>gen").await?,3);
    println!(
        "fixed_cut heads=3 concurrent={} publish_ms={} lag_ms={} catchup_ms={}",
        additions + 1,
        elapsed,
        result["index_lag"]["oldest_ms"],
        now.elapsed().as_millis()
    );
    Ok(())
}

#[tokio::test]
async fn restart_keeps_prior_publication_only_one_parallel_attempt_wins() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&lab, 1).await?;
    let initial = stage(&mut lab.db, &lab.gate).await?;
    let generation = library!(lab).publish(&mut lab.db, initial).await?;
    let mut second = connect(&lab.socket, &lab.fs, "coordinator").await?;
    let feed = Feed {
        lab: RefCell::new(&mut lab),
        calls: Cell::new(0),
    };
    drop(stage(&mut second, &feed).await?);
    let additions = feed.calls.get() - 1;
    assert!(additions > 0);
    drop(second);
    lab.reconnect().await?;
    let lagged = lookup(&mut lab).await?;
    assert_eq!(lagged["found"], 1);
    assert_eq!(lagged["generation"], generation);
    assert_eq!(lagged["index_lag"]["heads"], additions);
    assert!(lagged["index_lag"]["oldest_ms"].is_u64());
    assert_eq!(lagged["unknown_remainder"], true);
    let mut second = connect(&lab.socket, &lab.fs, "coordinator").await?;
    let a = stage(&mut lab.db, &lab.gate).await?;
    let b = stage(&mut second, &lab.gate).await?;
    let api = library!(lab);
    let (a, b) = tokio::join!(api.publish(&mut lab.db, a), api.publish(&mut second, b));
    let (generation, err) = match (a, b) {
        (Ok(n), Err(err)) | (Err(err), Ok(n)) => (n, err),
        _ => anyhow::bail!("exactly one publication must succeed"),
    };
    assert!(matches!(
        err.downcast_ref(),
        Some(unidock_model::Error::Stale)
    ));
    assert_eq!(
        lab.count("SELECT count(*) FROM srch_generation WHERE state='published'")
            .await?,
        1
    );
    let q: Lookup = serde_json::from_value(
        json!({"mode":"literal","term":"example","limit":50,"include_chunks":true}),
    )?;
    let reused = library!(lab).lookup(&mut lab.db, &q, None).await?;
    let chunks = reused["chunks"].as_array().unwrap();
    assert_eq!(chunks.len(), additions + 1);
    assert!(chunks.iter().all(|c| c["source"] == "lab"));
    let mut times = Vec::new();
    for _ in 0..20 {
        let start = Instant::now();
        let current = lookup(&mut lab).await?;
        times.push(start.elapsed().as_micros());
        assert_eq!(current["found"], additions + 1);
        assert_eq!(current["generation"], generation);
        assert_eq!(current["index_lag"]["heads"], 0);
        assert_eq!(current["index_lag"]["oldest_ms"], 0);
    }
    times.sort_unstable();
    println!(
        "restart heads={} lag_ms={} lookup_p95_us={}",
        additions + 1,
        lagged["index_lag"]["oldest_ms"],
        times[18]
    );
    Ok(())
}

#[tokio::test]
async fn changed_actor_or_revoked_origin_cannot_publish_or_reveal_a_hit() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add_document(&lab, 1, true).await?;
    let initial = stage(&mut lab.db, &lab.gate).await?;
    let generation = library!(lab).publish(&mut lab.db, initial).await?;
    let q: Lookup = serde_json::from_value(
        json!({"mode":"literal","term":"example","limit":50,"include_chunks":true}),
    )?;
    assert_ne!(
        library!(lab).lookup(&mut lab.db, &q, None).await?["found"],
        0
    );
    for other in [true, false] {
        let staged = stage(&mut lab.db, &lab.gate).await?;
        let mut p = lab.gate.library()?;
        if other {
            p.source = "other".into();
        } else {
            p.denied_anchors.push("anchor".into());
        }
        let api = Library {
            permit: &p,
            policy: &lab.gate,
        };
        let err = api.publish(&mut lab.db, staged).await.unwrap_err();
        assert!(matches!(
            err.downcast_ref(),
            Some(unidock_model::Error::Denied)
        ));
    }
    let staged = stage(&mut lab.db, &lab.gate).await?;
    lab.revoke().await?;
    assert!(library!(lab).publish(&mut lab.db, staged).await.is_err());
    let current = library!(lab).lookup(&mut lab.db, &q, None).await?;
    assert_eq!(current["generation"], generation);
    assert_eq!(current["found"], 0);
    assert_eq!(current["chunks"], json!([]));
    assert_eq!(current["index_lag"]["heads"], 0);
    Ok(())
}

struct EmptySource<'a>(&'a dyn PolicyGate);

impl PolicyGate for EmptySource<'_> {
    fn library(&self) -> Result<Permit> {
        let mut p = self.0.library()?;
        p.source = "other".into();
        Ok(p)
    }
    fn require(&self, _: &HostCommand, _: &str) -> Result<Permit> {
        anyhow::bail!("unexpected command from another source")
    }
}

#[tokio::test]
async fn publishing_an_empty_source_preserves_foreign_references_without_reading_them() -> Result<()>
{
    let mut lab = Lab::new(false).await?;
    add(&lab, 1).await?;
    let initial = stage(&mut lab.db, &lab.gate).await?;
    library!(lab).publish(&mut lab.db, initial).await?;
    add(&lab, 2).await?;
    let empty = EmptySource(&lab.gate);
    let next = stage(&mut lab.db, &empty).await?;
    let api = Library {
        permit: &empty.library()?,
        policy: &empty,
    };
    let next_generation = api.publish(&mut lab.db, next).await?;
    let q: Lookup = serde_json::from_value(
        json!({"mode":"literal","term":"example","limit":50,"include_chunks":true}),
    )?;
    let hidden = api.lookup(&mut lab.db, &q, None).await?;
    assert_eq!(hidden["found"], 0);
    assert_eq!(hidden["chunks"], json!([]));
    assert_eq!(hidden["index_lag"]["heads"], 0);
    let own = library!(lab).lookup(&mut lab.db, &q, None).await?;
    assert_eq!(own["found"], 1);
    assert_eq!(own["generation"], next_generation);
    assert_eq!(own["chunks"][0]["source"], "lab");
    assert_eq!(own["index_lag"]["heads"], 1);
    Ok(())
}

struct CheckGrants<'a> {
    gate: &'a dyn PolicyGate,
    calls: Cell<usize>,
    deny_at: Option<usize>,
}

impl PolicyGate for CheckGrants<'_> {
    fn uniform_search(&self, p: &Permit) -> Result<bool> {
        Ok(self.deny_at.is_none() && self.gate.uniform_search(p)?)
    }
    fn require(&self, c: &HostCommand, action: &str) -> Result<Permit> {
        self.calls.set(self.calls.get() + 1);
        ensure!(
            self.deny_at != Some(self.calls.get()),
            unidock_model::Error::Denied
        );
        self.gate.require(c, action)
    }
}

#[tokio::test]
async fn page_checks_grants_including_lookahead_and_closes_old_cursor_on_revoke() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add_document(&lab, 1, true).await?;
    add(&lab, 2).await?;
    add(&lab, 3).await?;
    let initial = stage(&mut lab.db, &lab.gate).await?;
    library!(lab).publish(&mut lab.db, initial).await?;
    let q: Lookup = serde_json::from_value(json!({"mode":"literal","term":"example","limit":1}))?;
    let mut token = None;
    for deny_at in [Some(1), Some(2), None] {
        let policy = CheckGrants {
            gate: &lab.gate,
            calls: Cell::new(0),
            deny_at,
        };
        let api = Library {
            permit: &lab.gate.library()?,
            policy: &policy,
        };
        let answer = api.lookup(&mut lab.db, &q, None).await;
        if deny_at.is_some() {
            assert!(matches!(
                answer.unwrap_err().downcast_ref(),
                Some(unidock_model::Error::Denied)
            ));
            let mut absent = q.clone();
            absent.term = "no-result".into();
            policy.calls.set(0);
            let error = api.lookup(&mut lab.db, &absent, None).await.unwrap_err();
            assert!(matches!(
                error.downcast_ref(),
                Some(unidock_model::Error::Denied)
            ));
            assert_eq!(lab.count("SELECT count(*) FROM srch_cursor").await?, 0);
            continue;
        }
        let first = answer?;
        assert_eq!(policy.calls.get(), 2);
        token = first["cursor"].as_str().map(str::to_owned);
        assert!(token.is_some());
        let next = api.lookup(&mut lab.db, &q, token.as_deref()).await?;
        assert_ne!(first["hits"][0]["title"], next["hits"][0]["title"]);
    }
    lab.revoke().await?;
    assert!(
        library!(lab)
            .lookup(&mut lab.db, &q, token.as_deref())
            .await
            .is_err()
    );
    let visible = lookup(&mut lab).await?;
    assert_eq!(visible["found"], 2);
    assert!(
        visible["hits"]
            .as_array()
            .unwrap()
            .iter()
            .all(|h| h["title"] != "test-1")
    );
    Ok(())
}

struct WriteDuringGrant<'a>(Feed<'a>);

impl PolicyGate for WriteDuringGrant<'_> {
    fn uniform_search(&self, p: &Permit) -> Result<bool> {
        self.0.lab.borrow().gate.uniform_search(p)
    }
    fn require(&self, c: &HostCommand, action: &str) -> Result<Permit> {
        // Add a revision between the candidate read and payload read.
        // This would hit lock_timeout if authorization retained a PG gate.
        self.0.library()?;
        self.0.require(c, action)
    }
}

#[tokio::test]
async fn page_rechecks_catalog_after_releasing_the_gate_for_grants() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&lab, 1).await?;
    let initial = stage(&mut lab.db, &lab.gate).await?;
    library!(lab).publish(&mut lab.db, initial).await?;
    for mode in ["literal", "full_text"] {
        for term in ["example", "unmatched"] {
            let mut q: Lookup =
                serde_json::from_value(json!({"mode":mode,"term":term,"limit":50}))?;
            let fast = library!(lab).lookup(&mut lab.db, &q, None).await?;
            q.include_chunks = true;
            let mut reference = library!(lab).lookup(&mut lab.db, &q, None).await?;
            reference.as_object_mut().unwrap().remove("chunks");
            assert_eq!(fast, reference);
        }
    }
    let permit = lab.gate.library()?;
    let mut db = connect(&lab.socket, &lab.fs, "coordinator").await?;
    let policy = WriteDuringGrant(Feed {
        lab: RefCell::new(&mut lab),
        calls: Cell::new(1),
    });
    let lib = Library {
        permit: &permit,
        policy: &policy,
    };
    let q: Lookup = serde_json::from_value(json!({"mode":"literal","term":"example","limit":1}))?;
    let error = lib.lookup(&mut db, &q, None).await.unwrap_err();
    assert!(matches!(
        error.downcast_ref(),
        Some(unidock_model::Error::Stale)
    ));
    assert_eq!(lab.count("SELECT count(*) FROM srch_cursor").await?, 0);
    assert_eq!(lookup(&mut lab).await?["index_lag"]["heads"], 1);
    Ok(())
}

#[tokio::test]
async fn tenant_filtered_connections_cannot_replace_the_global_generation() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&lab, 1).await?;
    let first = stage(&mut lab.db, &lab.gate).await?;
    let published = library!(lab).publish(&mut lab.db, first).await?;
    let next = stage(&mut lab.db, &lab.gate).await?;
    sqlx::query("SELECT set_config('unidock.tenant','lab',false)")
        .execute(&mut lab.db)
        .await?;
    assert!(stage(&mut lab.db, &lab.gate).await.is_err());
    assert!(library!(lab).publish(&mut lab.db, next).await.is_err());
    assert_eq!(
        lab.count("SELECT active_index FROM lib_gate").await?,
        published
    );
    Ok(())
}
