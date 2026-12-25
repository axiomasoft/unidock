use crate::helpers::*;
use crate::support::*;
use anyhow::Result;
use fasynthes_core::{PolicyGate, local::*};
use fasynthes_model::*;
use fasynthes_pg::{Cut, blocks, local, search::*};
use serde_json::{Value, json};
use sqlx::query;

pub(crate) async fn pixel_evidence() -> Result<()> {
    use fasynthes_pg::pages;
    use sqlx::Connection;
    let mut l = Lab::new(false).await?;
    let tr = serde_json::from_str::<Value>(include_str!(
        "../../../../tests/fixtures/examples.json"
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

pub(crate) async fn hidden_anchor_and_long_token() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let token = "Ж".repeat(1500);
    let raw = format!("privateCaption\n{} AБ-12 1 250\n", token).into_bytes();
    let c = synthetic_command(&raw);
    let r: Accepted = serde_json::from_value(
        l.exchange(packet(&c, false), Some(raw), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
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
    let bad=query("INSERT INTO srch_entry SELECT gen,snap,ref,99999,'x','{}' FROM srch_entry WHERE snap=$1 LIMIT 1")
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

pub(crate) async fn rights_and_observations() -> Result<()> {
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
    let snap = fasynthes_cli::Runtime {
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
        query("SELECT tag_set(1,doc,rev,'space','hidden','other',$1,$2,true) FROM lib_revision WHERE rev=$3")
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
    query("UPDATE srch_cursor SET expires=clock_timestamp()-interval '1 second'")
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
    query("UPDATE lib_gate SET ready=false")
        .execute(&mut admin)
        .await?;
    assert!(library!(l).next(&mut l.db, &scan, 10).await.is_err());
    assert_eq!(
        l.count("SELECT count(*) FROM srch_scan_item WHERE state='read'")
            .await?,
        0
    );
    assert!(library!(l).outcome(&mut l.db, &run, &[]).await.is_err());
    println!(
        "G10 tags=private-hidden,shared-visible expiry=Stale guard=closed pending_preserved=true G5 zero,error,absent,empty,empty_string,decimal distinct"
    );
    Ok(())
}
