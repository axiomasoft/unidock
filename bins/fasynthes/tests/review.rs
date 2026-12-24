//! Synthetic pixel fixtures 0,8 and x1000. No corpus labels or real models.
mod support;
use anyhow::Result;
use fasynthes_core::{PolicyGate, local::*};
use fasynthes_model::*;
use fasynthes_pg::{
    Cut, blocks, connect,
    local::{self, PixelGrant},
    pages,
    review::*,
    search::Library,
};
use serde_json::{Value, json};
use sqlx::{Connection, query, query_scalar};
use support::*;
const DIGIT: &str = "89504e470d0a1a0a0000000d494844520000000c000000080802000000428689a60000002b49444154789c63608081ffa800591c41612a4226712a22dd246437213310266135005d90a00a2c26610500dde4cb35ccfd01e60000000049454e44ae426082";
const NOTE: &str = "89504e470d0a1a0a0000000d494844520000001400000008080200000076ff48ba0000003449444154789c63f88f0a181818e00c0820c086eb818b228be023916d43b399189201530f0936235b4b943fe1ecff148081d30c00a5ec4bc3746492810000000049454e44ae426082";
struct Reader(&'static str);
impl LocalHandler for Reader {
    fn manifest(&self) -> Value {
        json!({"family":"trial","version":self.0,"operation":"read","schema":"local-answer/1",
            "model":"synthetic","weights":null,"language":"ru","dpi":72,"preprocessing":"none","training":false})
    }
    fn execute(&self, packet: &Packet) -> Result<Vec<Answer>> {
        Ok(packet
            .targets
            .keys()
            .map(|k| Answer {
                item: k.clone(),
                proposal: Some(json!({"spelling":if self.0=="first" {"8"}else{"0,8"}})),
                gap: None,
            })
            .collect())
    }
}
macro_rules! library {
    ($l:ident) => {
        Library {
            policy: &$l.gate,
            permit: &$l.gate.library()?,
        }
    };
}
macro_rules! actor {
    ($l:ident,$who:expr) => {
        Review {
            library: library!($l),
            actor: $who,
        }
    };
}

async fn snapshot(l: &mut Lab, version: &str) -> Result<(String, Plan, Vec<PixelGrant>)> {
    let source = json!([DIGIT, NOTE]).to_string().into_bytes();
    let c = synthetic_command(&source);
    let r: Accepted = serde_json::from_value(
        l.exchange(packet(&c, false), Some(source), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
    let spec = json!({"reader":"synthetic","version":version});
    query("INSERT INTO handler VALUES($1,'synthetic',$2,'reader',$3,'enabled')")
        .bind(digest(&spec))
        .bind(version)
        .bind(&spec)
        .execute(&mut l.db)
        .await?;
    let (snap, _) = blocks::start(&mut l.db, &c, &r, &l.gate.require(&c, "build")?, &spec).await?;
    let locs = [
        json!({"part":"p317","page":317}),
        json!({"part":"p492","page":492}),
    ];
    blocks::plan(&mut l.db, &snap, &locs, 1).await?;
    let mut grants = vec![];
    let mut inputs = vec![];
    for (page, raw, width) in [(317, DIGIT, 12), (492, NOTE, 20)] {
        let part = format!("p{page}");
        let mut tr = serde_json::from_str::<Value>(include_str!(
            "../../../plan/contracts/v1/examples.json"
        ))?["transform"]["ok"]
            .clone();
        tr["page"] = json!(page);
        tr["ink_check"] = json!(hash(hex::decode(raw)?));
        let data = json!({"v":1,"kind":"trControl","records":[tr]});
        let addr = |layer: &str, w: i64, h: i64| Address {
            v: 1,
            space: l.space.clone(),
            rev: r.rev.clone(),
            snap: snap.clone(),
            part: part.clone(),
            anchor: format!("{part}-{layer}"),
            selector: json!({"page":page,"layer":layer,"transform":hash(tr.to_string()),
            "polygon":[{"x":0,"y":0},{"x":w*1000000,"y":0},{"x":w*1000000,"y":h*1000000},{"x":0,"y":h*1000000}]}),
        };
        let m = addr("transform", 100, 100);
        let img = addr("poppler", width, 8);
        let ticket = pages::take(&mut l.db, &snap, &part, "read", 1).await?;
        let mut tx = l.db.begin().await?;
        pages::store(&mut tx,&ticket,&[
            json!({"ref":m.anchor,"selector":m.selector,"codec":"json1","hex":hex::encode(data.to_string()),"sha":hash(data.to_string())}),
            json!({"ref":img.anchor,"selector":img.selector,"codec":"png1","hex":raw,"sha":hash(hex::decode(raw)?)})
        ],None).await?;
        tx.commit().await?;
        let crop = [0, 0, width, 8];
        inputs.push(Input {
            item: part.clone(),
            address: img.clone(),
            crop: Some(crop),
        });
        inputs.push(Input {
            item: format!("tr{page}"),
            address: m,
            crop: None,
        });
        grants.push(PixelGrant {
            address: img,
            allowed: crop,
        });
    }
    blocks::seal(
        &mut l.db,
        &snap,
        &r.rev,
        1,
        &json!({"count":2,"inventory":locs}),
        false,
    )
    .await?;
    let target = inputs.remove(0);
    Ok((
        snap,
        Plan {
            windows: vec![Window {
                targets: vec![target],
                context: inputs,
                prior: vec![],
            }],
            default: Profile::Transcription,
            rules: None,
            documents: Default::default(),
            regions: Default::default(),
        },
        grants,
    ))
}

fn feedback(run: &str, command: &str, category: &str, proposal: &str) -> Value {
    json!({"v":1,"run":run,"window":0,"item":"p317","command":command,"reason":"inspection","category":category,"proposal":proposal})
}

async fn decide(
    l: &mut Lab,
    ids: &[String],
    head: &str,
    next: Option<&str>,
    action: &str,
    grants: &[PixelGrant],
) -> Result<()> {
    let proofs: Value = ids
        .iter()
        .map(|k| (k.clone(), json!(hash(json!([k, action, next]).to_string()))))
        .collect();
    actor!(l, "human")
        .decide(
            &mut l.db,
            Decision {
                command: &hash(proofs.to_string()),
                issues: ids,
                expected_head: head,
                replacement: next,
                action,
                evidence: &proofs,
            },
            grants,
        )
        .await
}

#[tokio::test]
async fn layered_correction() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let mut admin = connect(&l.socket, &l.fs, "postgres").await?;
    let (s, mut plan, g) = snapshot(&mut l, "before").await?;
    plan.windows[0].context.truncate(1);
    for reader in [Reader("first"), Reader("second")] {
        local::register(&mut l.db, &reader).await?;
    }
    let run = library!(l)
        .analyze(&mut l.db, "first", &plan, &Reader("first"), &g)
        .await?;
    let initial = library!(l).outcome(&mut l.db, &run, &g).await?;
    assert_eq!(
        initial["windows"][0]["outcomes"][0]["proposal"]["spelling"],
        "8"
    );
    let late: String = query_scalar("SELECT eid::text FROM event WHERE run=$1")
        .bind(&run)
        .fetch_one(&mut l.db)
        .await?;
    let second = library!(l)
        .analyze(&mut l.db, "other", &plan, &Reader("second"), &g)
        .await?;
    let analysis = actor!(l, "agent")
        .report(
            &mut l.db,
            &feedback(&second, "hypothesis", "analysis", "0,8"),
            &g,
        )
        .await?;
    let cmd = feedback(&run, "comma", "ocr", "0,8");
    let digit = actor!(l, "author").report(&mut l.db, &cmd, &g).await?;
    assert_eq!(
        actor!(l, "author").report(&mut l.db, &cmd, &g).await?,
        digit
    );
    assert!(
        actor!(l, "author")
            .report(&mut l.db, &feedback(&run, "comma", "ocr", "9"), &g)
            .await
            .is_err()
    );
    assert!(library!(l).outcome(&mut l.db, &run, &g).await.is_err());
    let mut sink = connect(&l.socket, &l.sink, "consumer").await?;
    assert_eq!(
        fasynthes_pg::delivery::apply(&mut l.db, &mut sink, "X", &late, &l.gate, false).await?,
        "stale"
    );
    assert_eq!(l.count("SELECT count(*) FROM amendment").await?, 2);
    assert_eq!(
        l.count("SELECT count(*) FROM affected_node WHERE node='*'")
            .await?,
        0
    );
    let ids = [digit.clone(), analysis.clone()];
    assert!(
        decide(&mut l, &ids, &s, None, "checking", &g)
            .await
            .is_err()
    );
    sqlx::raw_sql(
        "INSERT INTO reviewer VALUES('lab','human');
      INSERT INTO provenance SELECT sha,'demo','synthetic',sha256('source') FROM blob",
    )
    .execute(&mut admin)
    .await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &analysis, "general", "ocr", &g)
            .await?
    );
    decide(&mut l, &ids, &s, None, "checking", &g).await?;
    let (new, mut q, g2) = snapshot(&mut l, "after").await?;
    assert!(
        decide(&mut l, &ids[..1], &s, Some(&new), "fixed", &g)
            .await
            .is_err()
    );
    for _ in 0..2 {
        decide(&mut l, &ids, &s, Some(&new), "fixed", &g).await?;
    }
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "ocr", &g)
            .await?
    );
    let grant="INSERT INTO training_permission(grant_id,issue,purpose,processor,source,issuer,proof,expires)
        VALUES($1,$2,$3,'ocr','lab','owner',sha256('permission'),clock_timestamp()+interval '1 hour')";
    assert!(
        query(grant)
            .bind("f")
            .bind(&digit)
            .bind("general")
            .execute(&mut l.db)
            .await
            .is_err()
    );
    query(grant)
        .bind("g")
        .bind(&digit)
        .bind("general")
        .execute(&mut admin)
        .await?;
    assert!(
        actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "ocr", &g)
            .await?
    );
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "other", &g)
            .await?
    );
    assert!(
        actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "ocr", &[])
            .await
            .is_err()
    );
    for cohort in ["regression", "evaluation", "unknown", "synthetic"] {
        query("UPDATE provenance SET cohort=$1")
            .bind(cohort)
            .execute(&mut admin)
            .await?;
        assert_eq!(
            actor!(l, "human")
                .eligible(&mut l.db, &digit, "general", "ocr", &g)
                .await?,
            cohort == "synthetic"
        );
    }
    query(grant)
        .bind("invalidated")
        .bind(&analysis)
        .bind("general")
        .execute(&mut admin)
        .await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &analysis, "general", "ocr", &g)
            .await?
    );
    query(&grant.replace("+interval", "-interval"))
        .bind("expired")
        .bind(&digit)
        .bind("other")
        .execute(&mut admin)
        .await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &digit, "other", "ocr", &g)
            .await?
    );
    let technical = q.clone();
    q.windows[0].context.truncate(1);
    let corrected = library!(l)
        .analyze(&mut l.db, "corrected", &q, &Reader("second"), &g2)
        .await?;
    let checked = library!(l).outcome(&mut l.db, &corrected, &g2).await?;
    assert_eq!(
        checked["windows"][0]["outcomes"][0]["proposal"]["spelling"],
        "0,8"
    );
    let total = library!(l)
        .analyze(&mut l.db, "with_note", &technical, &Reader("second"), &g2)
        .await?;
    // The host computes just its affected projection. The library only sees the digest.
    let bill = library!(l).outcome(&mut l.db, &total, &g2).await?;
    let win = &bill["windows"][0];
    let lexeme = win["outcomes"][0]["proposal"]["spelling"].as_str().unwrap();
    let tenths = lexeme.replace(',', "").parse::<i64>()?;
    let revision = json!({"unit":"thousands","amount":tenths*1000/10,"rule":"scale-v2"});
    let eid: String = query_scalar("SELECT eid::text FROM event WHERE run=$1")
        .bind(&total)
        .fetch_one(&mut l.db)
        .await?;
    fasynthes_pg::delivery::apply(&mut l.db, &mut sink, "X", &eid, &l.gate, false).await?;
    let impact = json!({"run":total,"snap":new,"inputs":win["observations"],"profile":bill["scope"]["method"]});
    let proof = digest(&json!([impact, revision]));
    query("INSERT INTO sink.feedback VALUES($1::text::uuid,'X','unit',$2,$3,$4,$5,$6)")
        .bind(&l.space)
        .bind(&eid)
        .bind(win["outcomes"][0]["id"].as_str())
        .bind(impact)
        .bind(&revision)
        .bind(&proof)
        .execute(&mut sink)
        .await?;
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM sink.pending_feedback")
            .fetch_one(&mut sink)
            .await?,
        1
    );
    let note = actor!(l, "host")
        .report(
            &mut l.db,
            &feedback(&total, "unit", "consumer", &hex::encode(&proof)),
            &g2,
        )
        .await?;
    let one = std::slice::from_ref(&note);
    decide(&mut l, one, &new, None, "checking", &g2).await?;
    decide(&mut l, one, &new, None, "fixed", &g2).await?;
    let fixed: String =
        query_scalar("SELECT eid::text FROM quality_change WHERE issue=$1 AND state='fixed'")
            .bind(&note)
            .fetch_one(&mut l.db)
            .await?;
    for lost in [true, false] {
        fasynthes_pg::delivery::apply(&mut l.db, &mut sink, "X", &fixed, &l.gate, lost).await?;
    }
    assert_eq!(
        query_scalar::<_, Value>("SELECT result FROM sink.revised")
            .fetch_one(&mut sink)
            .await?["amount"],
        800
    );
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM sink.pending_feedback")
            .fetch_one(&mut sink)
            .await?,
        0
    );
    query(grant)
        .bind("h")
        .bind(&note)
        .bind("lab")
        .execute(&mut admin)
        .await?;
    assert!(
        actor!(l, "human")
            .eligible(&mut l.db, &note, "lab", "ocr", &g2)
            .await?
    );
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &note, "general", "ocr", &g2)
            .await?
    );
    query(grant)
        .bind("domain")
        .bind(&note)
        .bind("general")
        .execute(&mut admin)
        .await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &note, "general", "ocr", &g2)
            .await?
    );
    let recovered = actor!(l, "human")
        .pixel_example(&mut l.db, &digit, "general", "ocr", &g)
        .await?;
    assert_eq!(recovered["proposal"], "0,8");
    assert_eq!(recovered["pixels"]["tile_sha"], hash(hex::decode(DIGIT)?));
    assert_eq!(
        recovered["pixels"]["pixels_sha"],
        hash(hex::decode(recovered["pixels"]["rgb"].as_str().unwrap())?)
    );
    assert_eq!(
        recovered["observation"]["inputs"]["p317"]["address"]["snap"],
        s
    );
    assert_eq!(
        actor!(l, "human")
            .pixel_example(&mut l.db, &note, "lab", "ocr", &g2)
            .await?["proposal"],
        hex::encode(&proof)
    );
    assert!(
        actor!(l, "human")
            .pixel_example(&mut l.db, &digit, "general", "other", &g)
            .await
            .is_err()
    );
    assert_eq!(l.count("SELECT count(*) FROM head").await?, 1);
    std::fs::write(l.gate.0.join("restricted"), "p492-poppler\n")?;
    assert!(library!(l).outcome(&mut l.db, &total, &g2).await.is_err());
    assert!(
        actor!(l, "human")
            .eligible(&mut l.db, &note, "lab", "ocr", &g2)
            .await
            .is_err()
    );
    assert!(
        actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "ocr", &g)
            .await?
    );
    assert_eq!(
        library!(l).outcome(&mut l.db, &corrected, &g2).await?,
        checked
    );
    assert!(
        actor!(l, "human")
            .pixel_example(&mut l.db, &note, "lab", "ocr", &g2)
            .await
            .is_err()
    );
    // Checkpoint for the isolated PITR drill. Never run on a client database.
    if std::env::var_os("FS_PITR_CID").is_some() {
        let dir = std::path::PathBuf::from(std::env::var("FS_PITR_DIR")?);
        let file = std::fs::read_dir(&l.files.root)?.next().unwrap()?;
        std::fs::copy(file.path(), dir.join("original"))?;
        std::fs::write(dir.join("pair"), format!("{} {}", l.fs, l.sink))?;
        query("SELECT pg_create_restore_point('before_denial')")
            .execute(&mut admin)
            .await?;
    }
    query("INSERT INTO training_revocation VALUES('g','owner',sha256('stop'))")
        .execute(&mut admin)
        .await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "ocr", &g)
            .await?
    );
    assert!(
        actor!(l, "human")
            .pixel_example(&mut l.db, &digit, "general", "ocr", &g)
            .await
            .is_err()
    );
    std::fs::write(l.gate.0.join("restricted"), "")?;
    decide(&mut l, one, &new, None, "withdrawn", &g2).await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &note, "lab", "ocr", &g2)
            .await?
    );
    assert!(
        library!(l)
            .outcome(&mut l.db, &corrected, &g2)
            .await
            .is_err()
    );
    assert_eq!(l.count("SELECT count(*) FROM attempt").await?, 0);
    println!(
        "G14–17 synthetic 317 8 -> 0,8; 492 separate context, late event stale, no paid attempts"
    );
    Ok(())
}

#[tokio::test]
async fn missing_basis_and_history() -> Result<()> {
    for missing in [true, false] {
        let mut l = Lab::new(false).await?;
        let mut admin = connect(&l.socket, &l.fs, "postgres").await?;
        query("INSERT INTO reviewer VALUES('lab','human')")
            .execute(&mut admin)
            .await?;
        let (s, q, g) = snapshot(&mut l, "old").await?;
        local::register(&mut l.db, &Reader("first")).await?;
        let run = library!(l)
            .analyze(&mut l.db, "initial", &q, &Reader("first"), &g)
            .await?;
        let head = if missing {
            s.clone()
        } else {
            let (new, _, _) = snapshot(&mut l, "checked").await?;
            query("SELECT promote(1,rev,$1,$2) FROM snapshot WHERE snap=$2")
                .bind(&new)
                .bind(&s)
                .execute(&mut l.db)
                .await?;
            new
        };
        let issue = actor!(l, "reporter")
            .report(&mut l.db, &feedback(&run, "late", "ocr", "0,8"), &g)
            .await?;
        let ids = [issue];
        if missing {
            query("UPDATE replica SET state='lost' WHERE state='held'")
                .execute(&mut l.db)
                .await?;
            assert!(
                decide(&mut l, &ids, &head, None, "checking", &g)
                    .await
                    .is_err()
            );
            decide(&mut l, &ids, &head, None, "blocked", &g).await?;
            assert!(
                decide(&mut l, &ids, &head, Some(&head), "fixed", &g)
                    .await
                    .is_err()
            );
            assert!(library!(l).outcome(&mut l.db, &run, &g).await.is_err());
        } else {
            decide(&mut l, &ids, &head, None, "checking", &g).await?;
            assert!(
                decide(&mut l, &ids, &s, Some(&head), "fixed", &g)
                    .await
                    .is_err()
            );
            decide(&mut l, &ids, &head, Some(&head), "fixed", &g).await?;
            assert_eq!(
                l.count("SELECT count(*) FROM event WHERE kind='head.promoted'")
                    .await?,
                2
            );
            assert_eq!(l.count("SELECT count(*) FROM review_action WHERE action='fixed' AND details->>'historical_superseded'='true'").await?,1);
            assert!(
                query("SELECT promote(1,rev,$1,$2) FROM head")
                    .bind(&s)
                    .bind(&head)
                    .execute(&mut l.db)
                    .await
                    .is_err()
            );
        }
    }
    Ok(())
}

#[tokio::test]
async fn cpu_route_and_specialist() -> Result<()> {
    use fasynthes_core::routing::{Budget, Placement, Policy, Route};
    let mut l = Lab::new(false).await?;
    let (_, mut plan, g) = snapshot(&mut l, "policy").await?;
    let usage = fasynthes_pg::storage::usage(&mut l.db).await?;
    let layers = usage["layers"].as_array().unwrap();
    assert!(
        layers
            .iter()
            .any(|r| r["layer"] == "poppler" && r["codec"] == "png1" && r["blocks"] == 2)
    );
    assert!(
        layers
            .iter()
            .any(|r| r["layer"] == "transform" && r["codec"] == "json1" && r["blocks"] == 2)
    );
    let window = &mut plan.windows[0];
    window.targets.push(window.context.remove(1));
    let digit = &window.targets[0];
    let region = digit.region();
    let policy = Policy {
        operations: [("read".into(), "missing".into())].into(),
        documents: [(("read".into(), digit.address.rev.clone()), "ink".into())].into(),
        regions: [(("read".into(), region.clone()), "small".into())].into(),
    };
    let route = |method: &str, profile| Route {
        method: method.into(),
        operation: "read".into(),
        profile,
        placement: Placement::Here,
        memory_mib: 64,
        cpu_ms: 10,
        gpu: false,
        cost_usd8: Some(0),
        admitted: true,
    };
    let mut catalog = [
        route("ink", Profile::Ink),
        route("small", Profile::Transcription),
    ];
    let mut budget = Budget {
        memory_mib: 128,
        cpu_ms: 20,
        ..Default::default()
    };
    for (placement, error) in [
        (Placement::Worker, "remote_denied"),
        (Placement::Provider, "provider_denied"),
    ] {
        catalog[1].placement = placement;
        assert_eq!(
            policy.choose(&catalog, "read", digit, &mut budget).err(),
            Some(error)
        );
    }
    catalog[1].placement = Placement::Here;
    catalog[1].gpu = true;
    assert_eq!(
        policy.choose(&catalog, "read", digit, &mut budget).err(),
        Some("limit")
    );
    catalog[1].gpu = false;
    let decisions = policy.local_plan(&mut plan, &catalog, &mut budget);
    assert_eq!(decisions[&region].as_deref(), Ok("small"));
    assert_eq!(budget.cpu_ms, 0);
    let handler = Hybrid {
        specialist: &Reader("second"),
    };
    local::register(&mut l.db, &handler).await?;
    let run = library!(l)
        .analyze(&mut l.db, "hybrid", &plan, &handler, &g)
        .await?;
    let result = library!(l).outcome(&mut l.db, &run, &g).await?;
    let rows = &result["windows"][0]["outcomes"];
    assert_eq!(rows[0]["proposal"]["spelling"], "0,8");
    assert!(rows[1]["proposal"]["ink_pixels"].as_u64().unwrap() > 0);
    Ok(())
}

#[tokio::test]
async fn stale_computation_and_new_analysis() -> Result<()> {
    struct LoseContext(std::path::PathBuf);
    impl LocalHandler for LoseContext {
        fn manifest(&self) -> Value {
            Reader("lose_context").manifest()
        }
        fn execute(&self, packet: &Packet) -> Result<Vec<Answer>> {
            std::fs::write(&self.0, "p492-poppler\n")?;
            Reader("second").execute(packet)
        }
    }
    let mut l = Lab::new(false).await?;
    let (snap, q, g) = snapshot(&mut l, "analysis").await?;
    let handler = LoseContext(l.gate.0.join("restricted"));
    local::register(&mut l.db, &handler).await?;
    assert!(
        library!(l)
            .analyze(&mut l.db, "lost", &q, &handler, &g)
            .await
            .is_err()
    );
    assert_eq!(l.count("SELECT count(*) FROM run").await?, 0);
    std::fs::write(&handler.0, "")?;
    let mut admin = connect(&l.socket, &l.fs, "postgres").await?;
    query("INSERT INTO reviewer VALUES('lab','human')")
        .execute(&mut admin)
        .await?;
    for name in ["first", "second"] {
        local::register(&mut l.db, &Reader(name)).await?;
    }
    let old = library!(l)
        .analyze(&mut l.db, "old", &q, &Reader("first"), &g)
        .await?;
    let issue = actor!(l, "operator")
        .report(&mut l.db, &feedback(&old, "finding", "analysis", "0,8"), &g)
        .await?;
    let ids = std::slice::from_ref(&issue);
    decide(&mut l, ids, &snap, None, "checking", &g).await?;
    assert!(decide(&mut l, ids, &snap, None, "fixed", &g).await.is_err());
    let corrected = library!(l)
        .analyze(&mut l.db, "recheck", &q, &Reader("second"), &g)
        .await?;
    let new = library!(l).outcome(&mut l.db, &corrected, &g).await?;
    let evidence = json!({&issue: hex::encode(digest(&new["scope"]))});
    actor!(l, "human")
        .decide(
            &mut l.db,
            Decision {
                command: "verified",
                issues: ids,
                expected_head: &snap,
                replacement: None,
                action: "fixed",
                evidence: &evidence,
            },
            &g,
        )
        .await?;
    assert!(library!(l).outcome(&mut l.db, &old, &g).await.is_err());
    assert_eq!(library!(l).outcome(&mut l.db, &corrected, &g).await?, new);
    assert_eq!(
        l.count("SELECT count(*) FROM event WHERE kind='head.promoted'")
            .await?,
        1
    );
    Ok(())
}
