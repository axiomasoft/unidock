mod support;
use anyhow::{Result, ensure};
use fasynthes_core::PolicyGate;
use fasynthes_model::*;
use fasynthes_pg::{Cut, blocks, search::*};
use serde_json::{Value, json};
use sqlx::query;
use std::{collections::BTreeSet, time::Instant};
use support::*;

macro_rules! library {
    ($l:ident) => {
        Library {
            permit: &$l.gate.library()?,
            policy: &$l.gate,
        }
    };
}
fn lookup(s: &str) -> Lookup {
    Lookup {
        term: s.into(),
        mode: Mode::Literal,
        tag: None,
        limit: 8,
    }
}
fn question() -> Question {
    Question {
        term: "needle".into(),
        tag: None,
    }
}

async fn fixture(l: &mut Lab, slot: bool) -> Result<(String, String)> {
    // Independent source, before PG. Two files, 600 text parts each.
    let first = if slot { 601 } else { 1 };
    let label = if slot { "privateTitle" } else { "visible" };
    let source: Vec<_> = (first..first + 600)
        .map(|i| {
            (
                format!("p{i}"),
                format!("needle {label} {i} сталь 1.2"),
                if i == 1200 {
                    "50 конец детали FINAL"
                } else {
                    "50 конец детали"
                },
            )
        })
        .collect();
    let raw = serde_json::to_vec(&source)?;
    let mut c = command(slot);
    c.external.object_key = label.into();
    c.bytes = raw.len() as u64;
    c.sha = hash(&raw);
    let response = l
        .exchange(packet(&c, false), Some(raw), Cut::None, false)
        .await?;
    let r: Accepted = serde_json::from_value(response["data"].clone())?;
    let (snap, _) = blocks::start(
        &mut l.db,
        &c,
        &r,
        &l.gate.require(&c, "build")?,
        &l.worker.ready()?,
    )
    .await?;
    let mut loc: Vec<_> = source
        .iter()
        .map(|(part, _, _)| json!({"part":part}))
        .collect();
    if !slot {
        loc.extend([json!({"part":"blank"}), json!({"part":"visual"})])
    }
    blocks::plan(&mut l.db, &snap, &loc, 1).await?;
    for (i, item) in loc.iter().enumerate() {
        let key = item["part"].as_str().unwrap();
        let lease = blocks::claim(&mut l.db, 1, &format!("{snap}-{key}")).await?;
        let mut proofs = Vec::new();
        if let Some((_, a, b)) = source.get(i) {
            for (n, text) in [a.as_str(), b].iter().enumerate() {
                let row = json!({"row":n+1,"text":text,"cells":{},"strings":{}});
                blocks::put(
                    &mut l.db,
                    &lease,
                    n as i32,
                    &row,
                    &blocks::bounds(&row),
                    Cut::None,
                )
                .await?;
                proofs.push(hash(row.to_string()));
            }
        }
        blocks::finish(
            &mut l.db,
            &lease,
            &proofs,
            item,
            (key == "visual").then_some("not_reviewed"),
        )
        .await?;
    }
    blocks::seal(
        &mut l.db,
        &snap,
        &r.rev,
        1,
        &json!({"count":loc.len(),"inventory":loc}),
        false,
    )
    .await?;
    Ok((r.rev, snap))
}

#[tokio::test]
async fn crash_worker() -> Result<()> {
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

#[tokio::test]
async fn complete_inventory() -> Result<()> {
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
        .count("SELECT pg_total_relation_size('fs.search_entry')")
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
    assert_eq!(l.count("SELECT count(*) FROM contribution").await?, 62);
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
    assert_eq!(l.count("SELECT count(*) FROM contribution").await?, 1204);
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

use fasynthes_core::local::*;
use fasynthes_pg::local;
fn input(a: &Address, cell: &str) -> Input {
    let mut addr = a.clone();
    addr.selector.cell = cell.into();
    addr.anchor = anchor(&addr.part, coordinate(cell).unwrap().1);
    Input {
        item: cell.into(),
        address: serde_json::from_value(json!(addr)).unwrap(),
        crop: None,
    }
}
fn plan(windows: Vec<Window>) -> Plan {
    Plan {
        windows,
        default: Profile::Spelling,
        rules: None,
        documents: Default::default(),
        regions: Default::default(),
    }
}
struct Client(&'static str);
impl LocalHandler for Client {
    fn manifest(&self) -> Value {
        json!({"family":self.0,"version":"1","schema":"local-answer/1","operation":"read","rules":"1","implementation":hash(include_bytes!("scan.rs"))})
    }
    fn execute(&self, packet: &Packet) -> Result<Vec<Answer>> {
        let mut a = Technical.execute(packet)?;
        match self.0 {
            "missing" => a.clear(),
            "context" => a[0].item = "D3".into(),
            "duplicate" => a.push(a[0].clone()),
            "wrong" => a[0].proposal = Some(json!({"spelling":"0"})),
            "client" => {
                ensure!(packet.context.contains_key("D3"), "missing context")
            }
            _ => unreachable!(),
        }
        Ok(a)
    }
}
#[tokio::test]
async fn local_windows() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let a = l.build(false, false).await?;
    let b = l.build(true, false).await?;
    let before = l.counters();
    local::register(&mut l.db, &Technical).await?;
    let e = input(&a, "E3");
    let f = input(&a, "F3");
    let d = input(&b, "D3");
    let mut q = plan(vec![
        Window {
            targets: vec![e.clone()],
            context: vec![d.clone()],
            prior: vec![],
        },
        Window {
            targets: vec![f.clone()],
            context: vec![d.clone(), e.clone()],
            prior: vec![0],
        },
    ]);
    let run = library!(l)
        .analyze(&mut l.db, "first", &q, &Technical, &[])
        .await?;
    let original = library!(l).outcome(&mut l.db, &run, &[]).await?;
    let old = &original["windows"][1];
    assert_eq!(old["outcomes"][0]["proposal"]["spelling"], "600");
    assert_eq!(
        old["observations"]["F3"]["value"]["cell"]["formula"]["source"],
        "D3*E3"
    );
    assert_eq!(
        run,
        library!(l)
            .analyze(&mut l.db, "retry", &q, &Technical, &[])
            .await?
    );
    assert_eq!(l.count("SELECT count(*) FROM outcome").await?, 2);
    assert_eq!(
        l.count("SELECT count(*) FROM evidence WHERE use_as='context'")
            .await?,
        3
    );
    q.documents.insert(a.rev.clone(), Profile::Decimal);
    q.regions.insert(e.region(), Profile::Unavailable);
    let next = library!(l)
        .analyze(&mut l.db, "second", &q, &Technical, &[])
        .await?;
    let result = library!(l).outcome(&mut l.db, &next, &[]).await?;
    assert_eq!(result["state"], "partial");
    assert_eq!(
        result["windows"][0]["observations"]["E3"]["selection"],
        "region"
    );
    assert_eq!(
        result["windows"][0]["outcomes"][0]["reason"],
        "route_unavailable"
    );
    assert_eq!(
        result["windows"][1]["outcomes"][0]["proposal"]["decimal"],
        "600"
    );
    assert_eq!(
        result["windows"][1]["observations"]["F3"]["selection"],
        "revision"
    );
    let stage = fasynthes_pg::search::stage(&mut l.db, &l.gate).await?;
    library!(l).publish(&mut l.db, stage).await?;
    l.reconnect().await?;
    assert_eq!(original, library!(l).outcome(&mut l.db, &run, &[]).await?);
    let mut bad = q.clone();
    bad.windows[0].prior.push(1);
    assert!(
        library!(l)
            .analyze(&mut l.db, "cycle", &bad, &Technical, &[])
            .await
            .is_err()
    );
    let mut bad = q.clone();
    bad.windows[1].context.pop();
    bad.windows[1].targets.push(e);
    assert!(
        library!(l)
            .analyze(&mut l.db, "dup", &bad, &Technical, &[])
            .await
            .is_err()
    );
    q.regions.clear();
    for family in ["missing", "context", "duplicate", "wrong", "client"] {
        let h = Client(family);
        local::register(&mut l.db, &h).await?;
        let res = library!(l).analyze(&mut l.db, family, &q, &h, &[]).await;
        assert_eq!(res.is_ok(), family == "client", "{res:?}");
    }
    assert_eq!(l.count("SELECT count(*) FROM run").await?, 3);
    assert_eq!(
        l.count("SELECT count(*) FROM verdict WHERE decision='confirmed'")
            .await?,
        0
    );
    assert_eq!(before, l.counters());
    l.revoke().await?;
    assert!(library!(l).outcome(&mut l.db, &run, &[]).await.is_err());
    assert_eq!(l.cell(false, &a).await?["cache"]["lexeme"], "600");
    println!(
        "G5 E3/F3 D3 windows=2 profiles=spelling,decimal gap=route_unavailable context_revoked=true candidates_confirmed=0 opens_delta=0 sends_delta=0"
    );
    Ok(())
}

#[tokio::test]
async fn change_versions() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let a = l.build(false, false).await?;
    let stage = fasynthes_pg::search::stage(&mut l.db, &l.gate).await?;
    library!(l).publish(&mut l.db, stage).await?;
    let q = Question {
        term: "600".into(),
        tag: None,
    };
    let id = library!(l).start(&mut l.db, &q).await?;
    library!(l).next(&mut l.db, &id, 1).await?;
    let mut term = lookup("600");
    term.limit = 1;
    let token = library!(l).lookup(&mut l.db, &term, None).await?;
    ensure!(token["cursor"].is_string(), "no cursor");
    let raw = synthetic(
        "<sheetData><row r=\"3\"><c r=\"F3\"><f>D3+E3</f><v>125</v></c></row></sheetData>",
    )?;
    let mut c = synthetic_command(&raw);
    c.external.object_key = "0042".into();
    c.external.version_key = "100".into();
    c.version_no = 2;
    let r: Accepted = serde_json::from_value(
        l.exchange(packet(&c, false), Some(raw), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
    blocks::start(
        &mut l.db,
        &c,
        &r,
        &l.gate.require(&c, "build")?,
        &l.worker.ready()?,
    )
    .await?;
    assert!(
        library!(l)
            .lookup(&mut l.db, &term, token["cursor"].as_str())
            .await
            .is_err()
    );
    assert!(library!(l).next(&mut l.db, &id, 1).await.is_err());
    let old = library!(l).lookup(&mut l.db, &term, None).await?;
    assert_eq!(old["hits"][0]["unindexed_latest"], true);
    assert_eq!(
        library!(l).lookup(&mut l.db, &lookup("none"), None).await?["unknown_remainder"],
        true
    );
    let id = library!(l).start(&mut l.db, &q).await?;
    let report = library!(l).report(&mut l.db, &id, 0).await?;
    assert_eq!(report["items"][0]["reason"], "building");
    let snap = fasynthes_fasynthes::Runtime {
        db: &mut l.db,
        files: &l.files,
        worker: &l.worker,
        policy: &l.gate,
    }
    .build(&c, &r, false)
    .await?;
    let stage = fasynthes_pg::search::stage(&mut l.db, &l.gate).await?;
    library!(l).publish(&mut l.db, stage).await?;
    assert_eq!(
        library!(l).lookup(&mut l.db, &term, None).await?["found"],
        0
    );
    assert_eq!(
        library!(l).lookup(&mut l.db, &lookup("125"), None).await?["found"],
        1
    );
    let mut b = a.clone();
    b.rev = r.rev.clone();
    b.snap = snap.clone();
    local::register(&mut l.db, &Technical).await?;
    let mut observations = Vec::new();
    for (key, addr) in [("prior", &a), ("latest", &b)] {
        let plan = plan(vec![Window {
            targets: vec![input(addr, "F3")],
            context: vec![],
            prior: vec![],
        }]);
        let run = library!(l)
            .analyze(&mut l.db, key, &plan, &Technical, &[])
            .await?;
        observations.push(library!(l).outcome(&mut l.db,&run,&[]).await?["windows"][0]["observations"]["F3"]["value"].clone());
    }
    assert_ne!(
        observations[0]["formula_sha"],
        observations[1]["formula_sha"]
    );
    assert_eq!(observations[1]["lexeme"], "125");
    let mut admin = fasynthes_pg::connect(&l.socket, &l.fs, "postgres").await?;
    query(
        "INSERT INTO revision(rev,doc,version_no,depth,acl,availability,reason,retain_to)
        VALUES('lost',$1,3,0,'acl','missing','no_copy','infinity')",
    )
    .bind(&r.doc)
    .execute(&mut admin)
    .await?;
    query("INSERT INTO external_version VALUES($1,'101','[]','lost')")
        .bind(&r.doc)
        .execute(&mut admin)
        .await?;
    query("UPDATE gate SET catalog_epoch=catalog_epoch+1")
        .execute(&mut admin)
        .await?;
    assert_eq!(
        library!(l).lookup(&mut l.db, &lookup("125"), None).await?["hits"][0]["unindexed_latest"],
        true
    );
    let scan = library!(l).start(&mut l.db, &q).await?;
    let done = library!(l).next(&mut l.db, &scan, 100).await?;
    assert_eq!(done["missing"], 1);
    assert_eq!(done["revisions"], 3);
    assert_eq!(done["unknown_remainder"], true);
    query("SELECT report_issue(1,'defect','lab','issue',$1,'row3','reader',$2)")
        .bind(&snap)
        .bind(sha("issue"))
        .execute(&mut l.db)
        .await?;
    assert!(library!(l).report(&mut l.db, &scan, 0).await.is_err());
    assert_eq!(
        library!(l).lookup(&mut l.db, &lookup("125"), None).await?["found"],
        0
    );
    println!(
        "G10 stale=version building=true missing=1 formula_changed=true invalid_output=closed"
    );
    Ok(())
}

#[tokio::test]
async fn pixel_evidence() -> Result<()> {
    use fasynthes_pg::pages;
    use sqlx::Connection;
    let mut l = Lab::new(false).await?;
    let tr = serde_json::from_str::<Value>(include_str!(
        "../../../plan/contracts/v1/examples.json"
    ))?["transform"]["ok"]
        .clone();
    let raw = "89504e470d0a1a0a0000000d4948445200000004000000040802000000269309290000001049444154789c6360f8ff1f8188e300002d311fe1371a73700000000049454e44ae426082";
    let data = json!({"v":1,"kind":"trControl","records":[tr]});
    let source = json!([raw, data]).to_string().into_bytes();
    let c = synthetic_command(&source);
    let r: Accepted = serde_json::from_value(
        l.exchange(packet(&c, false), Some(source), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
    let (snap, _) = blocks::start(
        &mut l.db,
        &c,
        &r,
        &l.gate.require(&c, "build")?,
        &l.worker.ready()?,
    )
    .await?;
    let loc = json!({"part":"p1","page":1});
    blocks::plan(&mut l.db, &snap, std::slice::from_ref(&loc), 1).await?;
    let ticket = pages::take(&mut l.db, &snap, "p1", "read", 1).await?;
    let mut tx = l.db.begin().await?;
    let addr = |layer: &str, n: i64| Address {
        v: 1,
        space: l.space.clone(),
        rev: r.rev.clone(),
        snap: snap.clone(),
        part: "p1".into(),
        anchor: format!("p1-{layer}"),
        selector: json!({"page":1,"layer":layer,"transform":hash(tr.to_string()),
        "polygon":[{"x":0,"y":0},{"x":n,"y":0},{"x":n,"y":n},{"x":0,"y":n}]}),
    };
    let img = addr("poppler", 4000000);
    let matrix = addr("transform", 100000000);
    let packets = [
        json!({"ref":matrix.anchor,"selector":matrix.selector,"codec":"json1","hex":hex::encode(data.to_string()),"sha":hash(data.to_string())}),
        json!({"ref":img.anchor,"selector":img.selector,"codec":"png1","hex":raw,"sha":hash(hex::decode(raw)?)}),
    ];
    pages::store(&mut tx, &ticket, &packets, None).await?;
    tx.commit().await?;
    blocks::seal(
        &mut l.db,
        &snap,
        &r.rev,
        1,
        &json!({"count":1,"inventory":[loc]}),
        false,
    )
    .await?;
    let mut q = plan(vec![Window {
        targets: vec![Input {
            item: "region".into(),
            address: img.clone(),
            crop: Some([1, 1, 3, 3]),
        }],
        context: vec![Input {
            item: "matrix".into(),
            address: matrix,
            crop: None,
        }],
        prior: vec![],
    }]);
    q.default = Profile::Ink;
    local::register(&mut l.db, &Technical).await?;
    let grants = [local::PixelGrant {
        address: img,
        allowed: [1, 1, 3, 3],
    }];
    let id = library!(l)
        .analyze(&mut l.db, "image", &q, &Technical, &grants)
        .await?;
    let restored = library!(l).outcome(&mut l.db, &id, &grants).await?;
    let w = &restored["windows"][0];
    assert_eq!(w["outcomes"][0]["proposal"]["ink_pixels"], 4);
    assert_eq!(
        w["observations"]["region"]["value"]["pixels_sha"],
        hash([0, 255, 255].repeat(4))
    );
    assert!(w["observations"]["region"]["value"]["rgb"].is_null());
    assert!(library!(l).outcome(&mut l.db, &id, &[]).await.is_err());
    let mut bad = q.clone();
    bad.windows[0].targets[0].crop = Some([0, 0, 4, 4]);
    assert!(
        library!(l)
            .analyze(&mut l.db, "outside", &bad, &Technical, &grants)
            .await
            .is_err()
    );
    bad = q.clone();
    bad.windows[0].targets[0].address.selector["transform"] = json!(hash("forged"));
    assert!(
        library!(l)
            .analyze(&mut l.db, "forged", &bad, &Technical, &grants)
            .await
            .is_err()
    );
    q.windows[0].context.clear();
    assert!(
        library!(l)
            .analyze(&mut l.db, "missing", &q, &Technical, &grants)
            .await
            .is_err()
    );
    std::fs::write(l.gate.0.join("restricted"), "p1-transform\n")?;
    assert!(library!(l).outcome(&mut l.db, &id, &grants).await.is_err());
    println!(
        "G5 RGB=2x2 crop=[1,1,3,3] excess=denied forged_transform=denied missing_transform=denied revoked_transform=denied"
    );
    Ok(())
}

#[tokio::test]
async fn hidden_anchor_and_long_token() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let token = "Ж".repeat(1500);
    let raw = format!("privateCaption\n{} AБ-12 1 250\n", token).into_bytes();
    let c = synthetic_command(&raw);
    let r: Accepted = serde_json::from_value(
        l.exchange(packet(&c, false), Some(raw), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
    let snap = fasynthes_fasynthes::Runtime {
        db: &mut l.db,
        files: &l.files,
        worker: &l.worker,
        policy: &l.gate,
    }
    .build(&c, &r, false)
    .await?;
    let stage = fasynthes_pg::search::stage(&mut l.db, &l.gate).await?;
    library!(l).publish(&mut l.db, stage).await?;
    let mut term = lookup("AБ-12 1 250");
    assert_eq!(
        library!(l).lookup(&mut l.db, &term, None).await?["found"],
        1
    );
    assert_eq!(
        library!(l)
            .lookup(&mut l.db, &lookup("АБ-12"), None)
            .await?["found"],
        0
    );
    let q = Question {
        term: token,
        tag: None,
    };
    let scan = library!(l).start(&mut l.db, &q).await?;
    assert_eq!(library!(l).next(&mut l.db, &scan, 10).await?["matches"], 1);
    let bad=query("INSERT INTO search_entry SELECT gen,snap,ref,99999,'x','{}' FROM search_entry WHERE snap=$1 LIMIT 1")
        .bind(&snap).execute(&mut l.db).await;
    assert!(bad.is_err());
    std::fs::write(l.gate.0.join("restricted"), "part1-row1\n")?;
    assert!(library!(l).report(&mut l.db, &scan, 0).await.is_err());
    term.term = "privateCaption".into();
    let response = library!(l).lookup(&mut l.db, &term, None).await?;
    assert_eq!(response["found"], 0);
    assert!(!response.to_string().contains("privateCaption"));
    let scan = library!(l).start(&mut l.db, &q).await?;
    let report = library!(l).next(&mut l.db, &scan, 10).await?;
    assert_eq!(report["matches"], 1);
    let report = library!(l).report(&mut l.db, &scan, 0).await?;
    assert!(!report.to_string().contains("part1-row1"));
    std::fs::rename(l.gate.0.join("denials"), l.gate.0.join("offline"))?;
    assert!(l.gate.library().is_err());
    println!(
        "G10 long_utf8=3000 mixed_alphabets=distinct restricted_anchor=closed published_insert=denied authority_down=closed"
    );
    Ok(())
}

#[tokio::test]
async fn rights_and_observations() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let raw = synthetic(
        r#"<sheetData><row r="1"><c r="A1"><v>0</v></c>
        <c r="B1" t="e"><v>#N/A</v></c><c r="C1"/><c r="D1"><v/></c>
        <c r="E1" t="str"><v/></c><c r="F1"><v>1.250</v></c></row></sheetData>"#,
    )?;
    let c = synthetic_command(&raw);
    let r: Accepted = serde_json::from_value(
        l.exchange(packet(&c, false), Some(raw), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
    let snap = fasynthes_fasynthes::Runtime {
        db: &mut l.db,
        files: &l.files,
        worker: &l.worker,
        policy: &l.gate,
    }
    .build(&c, &r, false)
    .await?;
    let a = Address {
        v: 1,
        rev: r.rev,
        snap,
        part: "sheet1".into(),
        space: l.space.clone(),
        anchor: "row1".into(),
        selector: Selector { cell: "F1".into() },
    };
    let targets = ["A1", "B1", "C1", "D1", "E1", "F1"].map(|cell| input(&a, cell));
    let mut plan = plan(vec![Window {
        targets: targets.to_vec(),
        prior: vec![],
        context: vec![],
    }]);
    plan.default = Profile::Decimal;
    local::register(&mut l.db, &Technical).await?;
    let run = library!(l)
        .analyze(&mut l.db, "quality", &plan, &Technical, &[])
        .await?;
    let result = library!(l).outcome(&mut l.db, &run, &[]).await?;
    let window = &result["windows"][0];
    assert_eq!(window["outcomes"][0]["proposal"]["decimal"], "0");
    assert_eq!(window["observations"]["F1"]["value"]["lexeme"], "1.250");
    assert_eq!(window["outcomes"][5]["proposal"]["decimal"], "1.25");
    for (n, reason) in ["error", "absent", "empty", "empty_string"]
        .iter()
        .enumerate()
    {
        assert_eq!(window["outcomes"][n + 1]["reason"], *reason);
    }
    let staged = stage(&mut l.db, &l.gate).await?;
    library!(l).publish(&mut l.db, staged).await?;
    let tag = ["space".into(), "hidden".into()];
    let mut filtered = lookup("1.250");
    filtered.tag = Some(tag);
    for (kind, key, count) in [("private", "p", 0), ("shared", "s", 1)] {
        query("SELECT tag_set(1,doc,rev,'space','hidden','other',$1,$2,true) FROM revision WHERE rev=$3")
            .bind(kind).bind(key).bind(&a.rev).execute(&mut l.db).await?;
        assert_eq!(
            library!(l).lookup(&mut l.db, &filtered, None).await?["found"],
            count
        );
    }
    let mut q = lookup("0");
    q.limit = 1;
    let page = library!(l).lookup(&mut l.db, &q, None).await?;
    let token = page["cursor"].as_str().unwrap();
    let mut admin = fasynthes_pg::connect(&l.socket, &l.fs, "postgres").await?;
    query("UPDATE search_cursor SET expires=clock_timestamp()-interval '1 second'")
        .execute(&mut admin)
        .await?;
    assert_eq!(
        library!(l)
            .lookup(&mut l.db, &q, Some(token))
            .await
            .unwrap_err()
            .to_string(),
        "Stale"
    );
    let scan = library!(l).start(&mut l.db, &question()).await?;
    library!(l).prepare(&mut l.db, &scan, 10).await?;
    query("UPDATE gate SET ready=false")
        .execute(&mut admin)
        .await?;
    assert!(library!(l).next(&mut l.db, &scan, 10).await.is_err());
    assert_eq!(
        l.count("SELECT count(*) FROM scan_item WHERE state='read'")
            .await?,
        0
    );
    assert!(library!(l).outcome(&mut l.db, &run, &[]).await.is_err());
    println!(
        "G10 tags=private-hidden,shared-visible expiry=Stale guard=closed pending_preserved=true G5 zero,error,absent,empty,empty_string,decimal distinct"
    );
    Ok(())
}
