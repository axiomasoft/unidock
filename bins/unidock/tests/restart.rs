mod support;
use anyhow::Result;
use serde_json::{Value, json};
use std::process::Stdio;
use support::*;
use unidock_core::PolicyGate;
use unidock_pg::{Cut, blocks::*};

#[tokio::test]
async fn block_faults() -> Result<()> {
    for cut in [Cut::BeforeCommit, Cut::AfterCommit, Cut::None] {
        let mut l = Lab::new(false).await?;
        let c = command(false);
        let r = l.accept(false).await?;
        let (snap, _) = start(
            &mut l.db,
            &c,
            &r,
            &l.gate.require(&c, "build")?,
            &l.worker.ready()?,
        )
        .await?;
        plan(&mut l.db, &snap, &[json!({"part":"sheet1"})], 1).await?;
        let job = format!("{snap}-sheet1");
        let lease = claim(&mut l.db, 1, &job).await?;
        let row = json!({"row":3,"cells":{}});
        let loc = json!({"row":3});
        if cut == Cut::None {
            sqlx::query(
                "UPDATE wrk_job SET expires=clock_timestamp()-interval '1 second' WHERE job=$1",
            )
            .bind(&job)
            .execute(&mut l.db)
            .await?;
            sqlx::query("SELECT reap($1,sha256('expired'))")
                .bind(&job)
                .execute(&mut l.db)
                .await?;
            let new = claim(&mut l.db, 1, &job).await?;
            assert_eq!(new.fence, 2);
            assert!(
                put(&mut l.db, &lease, 0, &row, &loc, Cut::None)
                    .await
                    .unwrap_err()
                    .to_string()
                    .contains("lease lost")
            );
            put(&mut l.db, &new, 0, &row, &loc, Cut::None).await?;
            assert!(
                put(&mut l.db, &new, 0, &row, &json!({"row":4}), Cut::None)
                    .await
                    .unwrap_err()
                    .to_string()
                    .contains("block conflict")
            );
        } else {
            assert_eq!(
                put(&mut l.db, &lease, 0, &row, &loc, cut)
                    .await
                    .unwrap_err()
                    .to_string(),
                "UnknownCommit"
            );
            l.reconnect().await?;
            assert_eq!(
                l.count("SELECT count(*) FROM lib_block").await?,
                i64::from(cut == Cut::AfterCommit)
            );
            let eid = put(&mut l.db, &lease, 0, &row, &loc, Cut::None).await?;
            assert_eq!(eid, put(&mut l.db, &lease, 0, &row, &loc, Cut::None).await?);
        }
        for sql in [
            "SELECT count(*) FROM lib_block",
            "SELECT count(*) FROM lib_anchor",
            "SELECT count(*) FROM wrk_event WHERE kind='block.stored'",
        ] {
            assert_eq!(l.count(sql).await?, 1);
        }
    }
    Ok(())
}
#[tokio::test]
async fn partial_inventory() -> Result<()> {
    let mut l = Lab::new(false).await?;
    l.build(false, true).await?;
    assert_eq!(
        l.count("SELECT count(*) FROM lib_snapshot WHERE inventory='partial' AND expected IS NULL")
            .await?,
        1
    );
    assert_eq!(l.count("SELECT count(*) FROM lib_head").await?, 0);
    Ok(())
}
#[tokio::test]
async fn coordinator_without_originals() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let mut addresses = vec![];
    for slot in [false, true] {
        addresses.push((slot, l.build(slot, false).await?));
    }
    std::fs::rename(&l.files.root, l.tmp.path().join("offline"))?;
    let before = l.counters();
    for (slot, mut a) in addresses {
        for (key, value) in [("D3", "5"), ("E3", "120"), ("F3", "600")] {
            a.selector.cell = key.into();
            let mut child = l
                .binary()
                .arg("read")
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .spawn()?;
            serde_json::to_writer(child.stdin.take().unwrap(), &(command(slot), &a))?;
            let result = child.wait_with_output()?;
            assert!(result.status.success());
            let cell: Value = serde_json::from_slice(&result.stdout)?;
            assert_eq!(cell["cache"]["lexeme"], value);
            if key == "F3" {
                assert_eq!(cell["formula"]["source"], "D3*E3");
            }
        }
    }
    assert_eq!(l.counters(), before);
    Ok(())
}

#[tokio::test]
async fn kill_during_inventory_and_shared_string() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let input =
        synthetic(r#"<sheetData><row r="7"><c r="XFD7" t="s"><v>0</v></c></row></sheetData>"#)?;
    let c = synthetic_command(&input);
    let response = l
        .exchange(packet(&c, false), Some(input.clone()), Cut::None, false)
        .await?;
    let receipt: unidock_model::Accepted = serde_json::from_value(response["data"].clone())?;
    let (snap, _) = start(
        &mut l.db,
        &c,
        &receipt,
        &l.gate.require(&c, "build")?,
        &l.worker.ready()?,
    )
    .await?;
    for layer in ["xml", "sst"] {
        let mut s = l.worker.start()?;
        s.begin(&input, Some(&snap))?;
        let mut msg = s.receive()?;
        if layer == "sst" {
            assert_eq!(msg["layer"], "xml");
            s.resume("xml")?;
            msg = s.receive()?;
        }
        assert_eq!(msg["layer"], layer);
        assert!(msg["offset"].as_u64().unwrap() > 0);
        drop(s); // Session kills and reaps a worker waiting for the checkpoint ACK.
        l.reconnect().await?;
        assert_eq!(l.count("SELECT count(*) FROM lib_block").await?, 0);
        assert_eq!(std::fs::read_dir(&l.worker.work)?.count(), 0);
    }
    let built = unidock_cli::Runtime {
        db: &mut l.db,
        worker: &l.worker,
        files: &l.files,
        policy: &l.gate,
    }
    .build(&c, &receipt, false)
    .await?;
    assert_eq!(built, snap);
    let raw_rows = sqlx::query(
        "SELECT codec, body, raw_size, raw_sha::bytea, packed_sha::bytea FROM lib_block",
    )
    .fetch_all(&mut l.db)
    .await?;
    let mut found_xfd7 = 0usize;
    for r in raw_rows {
        use sqlx::Row;
        let dec = unidock_pg::blocks::decode_block(
            r.try_get::<&str, _>(0)?,
            r.try_get::<&[u8], _>(1)?,
            r.try_get::<i32, _>(2)?,
            r.try_get::<&[u8], _>(3)?,
            r.try_get::<&[u8], _>(4)?,
        )?;
        let val: Value = serde_json::from_slice(&dec)?;
        if val["strings"]["XFD7"] == "test" {
            found_xfd7 += 1;
        }
    }
    assert_eq!(found_xfd7, 1);
    Ok(())
}

#[tokio::test]
async fn large_cell_segments() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let value = "Я&amp;".repeat(220000);
    let input = synthetic(&format!(
        r#"<sheetData><row r="5"><c r="AZ5" t="inlineStr"><is><t>{value}</t></is></c></row></sheetData>"#
    ))?;
    let c = synthetic_command(&input);
    let response = l
        .exchange(packet(&c, false), Some(input), Cut::None, false)
        .await?;
    let r: unidock_model::Accepted = serde_json::from_value(response["data"].clone())?;
    let snap = unidock_cli::Runtime {
        db: &mut l.db,
        worker: &l.worker,
        files: &l.files,
        policy: &l.gate,
    }
    .build(&c, &r, false)
    .await?;
    assert!(
        l.count("SELECT count(*) FROM lib_block WHERE raw_size<=1048576")
            .await?
            > 2
    );
    l.reconnect().await?;
    let a = unidock_model::Address {
        v: 1,
        space: l.space.clone(),
        rev: r.rev,
        snap,
        part: "sheet1".into(),
        anchor: "row5".into(),
        selector: unidock_model::Selector { cell: "AZ5".into() },
    };
    let cell = read(&mut l.db, &l.gate.require(&c, "read")?, &c, &a).await?;
    assert_eq!(cell["cache"]["lexeme"], "Я&".repeat(220000));
    std::fs::write(l.gate.0.join("restricted"), "row5-s1\n")?;
    assert!(
        read(&mut l.db, &l.gate.require(&c, "read")?, &c, &a)
            .await
            .is_err()
    );
    Ok(())
}

#[tokio::test]
async fn previous_head_survives_corrupt_replica() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let a = l.build(false, false).await?;
    let c = command(false);
    let r = l.accept(false).await?;
    let mut next = l.worker.ready()?;
    next["version"] = json!("shadow");
    sqlx::query("INSERT INTO lib_handler VALUES($1,'xlsx','shadow','reader',$2,'enabled')")
        .bind(unidock_model::digest(&next))
        .bind(&next)
        .execute(&mut l.db)
        .await?;
    let (_, token) = start(&mut l.db, &c, &r, &l.gate.require(&c, "build")?, &next).await?;
    let path = l.files.root.join(token);
    let mut corrupt = book()?;
    corrupt[100] ^= 1;
    let sibling = l.tmp.path().join("corrupt");
    std::fs::write(&sibling, &corrupt)?;
    std::fs::rename(sibling, &path)?;
    use unidock_core::OriginalStore;
    assert!(
        l.files
            .open(path.file_name().unwrap().to_str().unwrap(), &c)
            .is_err()
    );
    unidock_pg::queue::interrupted(&mut l.db, &r.rev, "Corrupt").await?;
    assert_eq!(
        l.count("SELECT count(*) FROM lib_head JOIN lib_snapshot USING(snap) WHERE state='sealed'")
            .await?,
        1
    );
    assert_eq!(l.cell(false, &a).await?["cache"]["lexeme"], "600");
    assert_eq!(std::fs::read(path)?, corrupt);
    Ok(())
}

#[tokio::test]
async fn concurrent_puts() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let c = command(false);
    let r = l.accept(false).await?;
    let (snap, _) = start(
        &mut l.db,
        &c,
        &r,
        &l.gate.require(&c, "build")?,
        &l.worker.ready()?,
    )
    .await?;
    plan(&mut l.db, &snap, &[json!({"part":"sheet1"})], 1).await?;
    let lease = std::sync::Arc::new(claim(&mut l.db, 1, &format!("{snap}-sheet1")).await?);
    let mut writers = vec![];
    let barrier = std::sync::Arc::new(std::sync::Barrier::new(16));
    for _ in 0..16 {
        let lease = lease.clone();
        let fs = l.fs.clone();
        let sock = l.socket.clone();
        let barrier = barrier.clone();
        writers.push(std::thread::spawn(move || {
            barrier.wait();
            tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?
                .block_on(async move {
                    let mut db = unidock_pg::connect(&sock, &fs, "coordinator").await?;
                    put(
                        &mut db,
                        &lease,
                        0,
                        &json!({"row":1,"cells":{}}),
                        &json!({"row":1}),
                        Cut::None,
                    )
                    .await
                })
        }));
    }
    let mut events = std::collections::BTreeSet::new();
    for writer in writers {
        events.insert(writer.join().unwrap()?);
    }
    assert_eq!(events.len(), 1);
    assert_eq!(
        l.count("SELECT count(*) FROM wrk_event WHERE kind='block.stored'")
            .await?,
        1
    );
    assert_eq!(l.count("SELECT count(*) FROM lib_anchor").await?, 1);
    assert_eq!(l.count("SELECT count(*) FROM lib_block").await?, 1);
    Ok(())
}

#[tokio::test]
async fn scratch_exhaustion_and_timeout() -> Result<()> {
    use unidock_core::Probe;
    let l = Lab::new(false).await?;
    let mut tiny = l.worker.clone();
    tiny.work = std::env::var("FS_FULL")?.into();
    let input = book()?;
    let before = std::time::Instant::now();
    assert_eq!(tiny.probe(&input).unwrap_err().to_string(), "Limit");
    assert!(before.elapsed().as_secs() < 5);
    // An unlinked mmap keeps the last page charged until the reader is reaped.
    let check = tiny.work.join("free-page");
    std::fs::write(&check, [0; 4096])?;
    std::fs::remove_file(check)?;
    assert_eq!(l.worker.probe(&input)?["result"], "supported");
    let mut stalled = l.worker.start()?;
    let start = std::time::Instant::now();
    assert!(stalled.receive().is_err());
    assert!((27..=34).contains(&start.elapsed().as_secs()));
    drop(stalled);
    assert_eq!(l.worker.probe(&input)?["result"], "supported");
    Ok(())
}

#[tokio::test]
async fn two_stages_and_immutable_head() -> Result<()> {
    // Exercise the stage barrier with synthetic payloads. No OCR engine is enabled.
    let mut l = Lab::new(false).await?;
    let c = command(false);
    let r = l.accept(false).await?;
    let (snap, _) = start(
        &mut l.db,
        &c,
        &r,
        &l.gate.require(&c, "build")?,
        &l.worker.ready()?,
    )
    .await?;
    let loc = json!({"part":"sheet1"});
    plan(&mut l.db, &snap, std::slice::from_ref(&loc), 1).await?;
    sqlx::query("INSERT INTO wrk_job(job,snap,part,stage,work_sha,epoch,state) VALUES('second',$1,'sheet1','ocr',sha256('second'),1,'ready')").bind(&snap).execute(&mut l.db).await?;
    let one = claim(&mut l.db, 1, &format!("{snap}-sheet1")).await?;
    assert_eq!(
        l.count("SELECT count(*) FROM claim(1,'worker',60)").await?,
        0
    );
    let first = json!({"row":1,"cells":{}});
    put(&mut l.db, &one, 0, &first, &bounds(&first), Cut::None).await?;
    let mut hashes = vec![unidock_model::hash(first.to_string())];
    finish(&mut l.db, &one, &hashes, &loc, None).await?;
    assert_eq!(
        l.count("SELECT count(*) FROM lib_part WHERE state='pending'")
            .await?,
        1
    );
    let end = json!({"count":1,"inventory":[loc]});
    assert!(
        seal(&mut l.db, &snap, &r.rev, 1, &end, false)
            .await
            .is_err()
    );
    let fence = l
        .count("SELECT fence FROM claim(1,'worker',60) WHERE job='second'")
        .await?;
    let two = Lease {
        fence,
        epoch: 1,
        part: one.part.clone(),
        job: "second".into(),
        done: false,
    };
    assert!(
        put(&mut l.db, &two, 0, &first, &bounds(&first), Cut::None)
            .await
            .is_err()
    );
    let next = json!({"row":2,"cells":{}});
    put(&mut l.db, &two, 1, &next, &bounds(&next), Cut::None).await?;
    hashes.push(unidock_model::hash(next.to_string()));
    finish(&mut l.db, &two, &hashes, &loc, None).await?;
    assert_eq!(l.count("SELECT count(*) FROM lib_part WHERE state='stored' AND blocks=2 AND proof=(SELECT sha256(string_agg(stage_proof::bytea,''::bytea ORDER BY stage COLLATE \"C\")) FROM wrk_job)").await?,1);
    seal(&mut l.db, &snap, &r.rev, 1, &end, false).await?;
    for stmt in [
        "DELETE FROM lib_block",
        "UPDATE lib_block SET body='bad'",
        "UPDATE lib_replica SET state='removed'",
        "DELETE FROM lib_replica",
        "UPDATE lib_part SET blocks=0",
    ] {
        assert!(
            sqlx::query(stmt).execute(&mut l.db).await.is_err(),
            "{stmt}"
        );
    }
    assert_eq!(
        l.count("SELECT count(*) FROM lib_replica WHERE state='held'")
            .await?,
        1
    );
    Ok(())
}
