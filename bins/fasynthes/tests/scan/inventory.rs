use crate::helpers::*;
use crate::support::*;
use anyhow::{Result, ensure};
use fasynthes_core::PolicyGate;
use fasynthes_model::*;
use fasynthes_pg::{blocks, search::*};
use serde_json::json;
use std::{collections::BTreeSet, time::Instant};

pub(crate) async fn crash_worker() -> Result<()> {
    if let Ok(id) = std::env::var("E07_SCAN") {
        let mut db = fasynthes_pg::connect(
            std::path::Path::new(&std::env::var("FS_SOCKET")?),
            &std::env::var("FS_DB")?,
            "coordinator",
        )
        .await?;
        let gate = fasynthes_io::policy_client::Policy::local(std::env::var("E07_POLICY")?.into());
        Library {
            permit: &gate.library()?,
            policy: &gate,
        }
        .prepare(&mut db, &id, 37)
        .await?;
        std::process::exit(83);
    }
    Ok(())
}

pub(crate) async fn complete_inventory() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let (r1, s1) = fixture(&mut l, false).await?;
    let (r2, s2) = fixture(&mut l, true).await?;
    let counters = l.counters();
    let expected: BTreeSet<_> = (1..=1200)
        .map(|i| (if i <= 600 { &s1 } else { &s2 }.clone(), format!("p{i}")))
        .collect();
    let clock = Instant::now();
    let staged = stage(&mut l.db, &l.gate).await?;
    let generation = library!(l).publish(&mut l.db, staged).await?;
    println!("E07 built_ms={}", clock.elapsed().as_millis());
    let q = lookup("needle");
    let clock = Instant::now();
    let result = library!(l).lookup(&mut l.db, &q, None).await?;
    println!("E07 first_us={}", clock.elapsed().as_micros());
    assert_eq!(result["found"], 8);
    let token = result["cursor"].as_str().unwrap();
    assert!(
        library!(l)
            .lookup(&mut l.db, &lookup("x"), Some(token))
            .await
            .is_err()
    );
    let page = library!(l).lookup(&mut l.db, &q, Some(token)).await?;
    assert_ne!(page["hits"], result["hits"]);
    let mut phrase = lookup("СТАЛЬ 1.250 конец");
    phrase.mode = Mode::FullText;
    for term in [lookup("1.250 конец"), phrase, lookup("FINAL")] {
        let page = library!(l).lookup(&mut l.db, &term, None).await?;
        assert_eq!(page["found"], if term.term == "FINAL" { 1 } else { 8 });
        assert_eq!(
            page["hits"][0]["mapping"]["ranges"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
    }
    let mut lookup_us = Vec::new();
    let mut read_us = Vec::new();
    let (_, source, _) = fasynthes_pg::binding(&mut l.db, &r2).await?;
    let tail = Address {
        v: 1,
        space: l.space.clone(),
        rev: r2.clone(),
        snap: s2.clone(),
        part: "p1200".into(),
        anchor: "p1200-row2".into(),
        selector: Selector {
            cell: String::new(),
        },
    };
    for _ in 0..20 {
        let now = Instant::now();
        let hits = library!(l).lookup(&mut l.db, &q, None).await?;
        lookup_us.push(now.elapsed().as_micros());
        assert_eq!(hits["hits"], result["hits"]);
        let now = Instant::now();
        let row = blocks::row(&mut l.db, &l.gate.require(&source, "read")?, &source, &tail).await?;
        read_us.push(now.elapsed().as_micros());
        assert_eq!(row["text"], "50 конец детали FINAL");
    }
    lookup_us.sort_unstable();
    read_us.sort_unstable();
    let size = l
        .count("SELECT pg_total_relation_size('fs.srch_entry')")
        .await?;
    println!(
        "E07 lookup_us_p50_p95={},{} read_us_p50_p95={},{} index_bytes={size}",
        lookup_us[9], lookup_us[18], read_us[9], read_us[18]
    );
    let id = library!(l).start(&mut l.db, &question()).await?;
    let before = library!(l).next(&mut l.db, &id, 25).await?;
    assert_eq!(before["pending"], 1179);
    let child = std::process::Command::new(std::env::current_exe()?)
        .args(["--exact", "crash_worker"])
        .env("E07_SCAN", &id)
        .env("FS_DB", &l.fs)
        .env("E07_POLICY", &l.gate.0)
        .status()?;
    assert_eq!(child.code(), Some(83));
    l.reconnect().await?;
    assert_eq!(l.count("SELECT count(*) FROM srch_contribution").await?, 62);
    let after = library!(l).report(&mut l.db, &id, 0).await?;
    assert_eq!(after["pending"], 1179);
    let start = Instant::now();
    let done = loop {
        let v = library!(l).next(&mut l.db, &id, 100).await?;
        if v["closed"] == true {
            break v;
        }
    };
    println!("E07 resume_ms={} {}", start.elapsed().as_millis(), done);
    assert_eq!(done["matches"], 1200);
    assert_eq!(done["parts"], 1202);
    assert_eq!(done["gaps"], 1);
    assert_eq!(done["empty"], 1);
    assert_eq!(done, library!(l).next(&mut l.db, &id, 100).await?);
    let mut csv = String::from("pos,rev,snap,part,state,reason,blocks,matches,first_ref,proof\n");
    let mut got = BTreeSet::new();
    let mut pos = 0;
    while pos < 1204 {
        let page = library!(l).report(&mut l.db, &id, pos).await?;
        let rows = page["items"].as_array().unwrap();
        ensure!(!rows.is_empty(), "lost position");
        for row in rows {
            pos += 1;
            assert_eq!(row["pos"], pos);
            let v = &row["result"];
            let fields = [
                &row["pos"],
                &v["rev"],
                &v["snap"],
                &v["part"],
                &v["state"],
                &v["reason"],
                &v["blocks"],
                &v["matches"],
                &v["first"]["ranges"][0]["address"]["ref"],
                &row["proof"],
            ];
            let values = fields.map(|x| {
                if x.is_null() {
                    String::new()
                } else if let Some(t) = x.as_str() {
                    t.to_owned()
                } else {
                    x.to_string()
                }
            });
            csv.push_str(&values.join(","));
            csv.push('\n');
            if v["state"] == "stored" {
                assert!(got.insert((
                    v["snap"].as_str().unwrap().to_owned(),
                    v["part"].as_str().unwrap().to_owned()
                )));
                assert_eq!(v["matches"], 1);
            }
            if pos == 1204 {
                assert_eq!(v["part"], "p1200");
                println!("E07 last={v}")
            }
        }
    }
    assert_eq!(expected, got);
    assert_eq!(
        l.count("SELECT count(*) FROM srch_contribution").await?,
        1204
    );
    let query_tail = Question {
        term: "1.250 конец детали FINAL".into(),
        tag: None,
    };
    let now = Instant::now();
    let stream = library!(l).start(&mut l.db, &query_tail).await?;
    loop {
        let summary = library!(l).next(&mut l.db, &stream, 128).await?;
        if summary["closed"] == true {
            assert_eq!(summary["matches"], 1);
            println!(
                "E07 strict_ms={} bytes={} matched=1",
                now.elapsed().as_millis(),
                summary["bytes"]
            );
            break;
        }
    }
    let final_page = library!(l).report(&mut l.db, &stream, 1203).await?;
    let last = &final_page["items"][0]["result"];
    assert_eq!(last["part"], "p1200");
    assert_eq!(last["first"]["ranges"][1]["address"]["ref"], "p1200-row2");
    assert_eq!(last["matches"], 1);
    let id2 = library!(l).start(&mut l.db, &question()).await?;
    library!(l).next(&mut l.db, &id2, 2).await?;
    let staged = stage(&mut l.db, &l.gate).await?;
    assert_eq!(
        library!(l).lookup(&mut l.db, &q, None).await?["generation"],
        generation
    );
    library!(l).publish(&mut l.db, staged).await?;
    assert!(
        library!(l)
            .lookup(&mut l.db, &q, Some(token))
            .await
            .is_err()
    );
    assert!(library!(l).next(&mut l.db, &id2, 1).await.is_err());
    let staged = stage(&mut l.db, &l.gate).await?;
    let tag = ["local".into(), "blue".into()];
    library!(l)
        .tag(&mut l.db, &r1, tag.clone(), false, "tag1", true)
        .await?;
    assert!(library!(l).publish(&mut l.db, staged).await.is_err());
    assert_eq!(
        library!(l).lookup(&mut l.db, &q, None).await?["generation"],
        generation + 1
    );
    let mut filtered = lookup("privateTitle");
    filtered.tag = Some(tag.clone());
    assert_eq!(
        library!(l).lookup(&mut l.db, &filtered, None).await?["found"],
        0
    );
    filtered.term = "visible".into();
    assert_eq!(
        library!(l).lookup(&mut l.db, &filtered, None).await?["found"],
        8
    );
    library!(l)
        .tag(&mut l.db, &r1, tag, false, "tag2", false)
        .await?;
    assert_eq!(
        library!(l).lookup(&mut l.db, &filtered, None).await?["found"],
        0
    );
    let stale = library!(l).lookup(&mut l.db, &q, None).await?;
    let id3 = library!(l).start(&mut l.db, &question()).await?;
    library!(l).next(&mut l.db, &id3, 10).await?;
    l.revoke().await?;
    assert!(
        library!(l)
            .lookup(&mut l.db, &q, stale["cursor"].as_str())
            .await
            .is_err()
    );
    assert!(library!(l).report(&mut l.db, &id3, 0).await.is_err());
    assert!(library!(l).next(&mut l.db, &id3, 1).await.is_err());
    let clean = library!(l)
        .lookup(&mut l.db, &lookup("privateTitle"), None)
        .await?;
    assert_eq!(clean["found"], 0);
    let fresh = library!(l).start(&mut l.db, &question()).await?;
    loop {
        let v = library!(l).next(&mut l.db, &fresh, 100).await?;
        if v["closed"] == true {
            assert_eq!(v["matches"], 600);
            assert_eq!(v["parts"], 602);
            break;
        }
    }
    let visible = library!(l).lookup(&mut l.db, &q, None).await?;
    for secret in [&s2, &r2, "privateTitle", "FINAL"] {
        assert!(
            !json!([
                clean,
                visible,
                library!(l).report(&mut l.db, &fresh, 0).await?
            ])
            .to_string()
            .contains(secret)
        );
    }
    assert_eq!(counters, l.counters());
    if let Some(dir) = std::env::var_os("FS_E07_OUTPUT") {
        std::fs::write(std::path::Path::new(&dir).join("inventory.csv"), csv)?;
    }
    println!(
        "E07 restart=83 pending=1179 prepared=37 unique=1200 revoked=600 opens_delta=0 sends_delta=0"
    );
    Ok(())
}
