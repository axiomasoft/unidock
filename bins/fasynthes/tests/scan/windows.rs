use crate::helpers::*;
use crate::support::*;
use anyhow::{Result, ensure};
use fasynthes_core::{PolicyGate, local::*};
use fasynthes_model::*;
use fasynthes_pg::{Cut, blocks, local, search::*};
use sqlx::query;

pub(crate) async fn local_windows() -> Result<()> {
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
    assert_eq!(l.count("SELECT count(*) FROM wrk_outcome").await?, 2);
    assert_eq!(
        l.count("SELECT count(*) FROM wrk_evidence WHERE use_as='context'")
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
    assert_eq!(l.count("SELECT count(*) FROM wrk_run").await?, 3);
    assert_eq!(
        l.count("SELECT count(*) FROM wrk_verdict WHERE decision='confirmed'")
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

pub(crate) async fn change_versions() -> Result<()> {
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
    let snap = fasynthes_cli::Runtime {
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
        "INSERT INTO lib_revision(rev,doc,version_no,depth,acl,availability,reason,retain_to)
        VALUES('lost',$1,3,0,'acl','missing','no_copy','infinity')",
    )
    .bind(&r.doc)
    .execute(&mut admin)
    .await?;
    query("INSERT INTO hst_external_version VALUES($1,'101','[]','lost')")
        .bind(&r.doc)
        .execute(&mut admin)
        .await?;
    query("UPDATE lib_gate SET catalog_epoch=catalog_epoch+1")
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
