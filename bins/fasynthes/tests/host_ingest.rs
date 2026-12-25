mod support;
use anyhow::Result;
use fasynthes_io::host;
use fasynthes_model::*;
use fasynthes_pg::Cut;
use serde_json::{Value, json};
use std::os::unix::net::UnixStream;
use support::*;
async fn clean(l: &mut Lab) -> Result<()> {
    assert_eq!(l.count("SELECT count(*) FROM lib_revision").await?, 0);
    assert_eq!(l.counters().1, 0);
    Ok(())
}
#[tokio::test]
async fn wire_refusals() -> Result<()> {
    for key in [
        "path",
        "url",
        "handle",
        "source",
        "duplicate",
        "float",
        "sha",
        "truncated",
        "quota",
        "worker",
        "peer",
        "oversize",
    ] {
        let mut l = Lab::new(false).await?;
        let input = b"synthetic".to_vec();
        let mut c = synthetic_command(&input);
        let mut v: Value = serde_json::from_slice(&packet(&c, false))?;
        let mut data = None;
        let mut raw = None;
        match key {
            "peer" => {
                let (s, _) = UnixStream::pair()?;
                assert!(host::peer(&s, unsafe { libc::getuid() } + 1).is_err());
            }
            "worker" => {
                l.worker.path = std::env::current_exe()?;
                assert!(l.worker.ready().is_err());
            }
            "duplicate" => {
                raw = Some(
                    v.to_string()
                        .replace("\"kind\":", "\"kind\":\"document\",\"kind\":"),
                )
            }
            "float" => {
                raw = Some(
                    v.to_string()
                        .replace("\"version_no\":1", "\"version_no\":1.0"),
                )
            }
            "sha" => {
                c.sha = "0".repeat(64);
                v["payload"] = json!(c);
                data = Some(input);
            }
            "truncated" => data = Some(input),
            "quota" => {
                sqlx::query("UPDATE lib_resource_pool SET capacity=1")
                    .execute(&mut l.db)
                    .await?;
            }
            "oversize" => v["payload"]["bytes"] = json!(MAX + 1),
            _ => v["payload"][key] = json!("untrusted"),
        }
        if !matches!(key, "peer" | "worker") {
            let answer = l
                .exchange(
                    raw.unwrap_or_else(|| v.to_string()).into_bytes(),
                    data,
                    Cut::None,
                    key == "truncated",
                )
                .await?;
            assert_eq!(answer["status"], "error", "{key}");
            if matches!(key, "oversize" | "quota") {
                assert_eq!(answer["error"], "Limit")
            }
        }
        clean(&mut l).await?;
    }
    Ok(())
}
#[tokio::test]
async fn refuse_packages() -> Result<()> {
    let mut double = archive(&[("[Content_Types].xml", "a"), ("[Content_TypeZ].xml", "b")])?;
    for i in 0..double.len() - 19 {
        if double[i..].starts_with(b"[Content_TypeZ].xml") {
            double[i + 13] = b's';
        }
    }
    let mut encrypted = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1".to_vec();
    encrypted.extend("EncryptedPackage".encode_utf16().flat_map(u16::to_le_bytes));
    let names: Vec<_> = (0..257).map(|i| format!("member{i}")).collect();
    let members: Vec<_> = names.iter().map(|name| (name.as_str(), "x")).collect();
    let expanded = archive(&[("large", &"x".repeat(EXPANDED as usize + 1))])?;
    assert!(expanded.len() <= MAX as usize);
    for (raw, reason) in [
        (archive(&members)?, "Limit"),
        (expanded, "Limit"),
        (archive(&[("test", "zip")])?, "requires_expansion"),
        (
            archive(&[("xl/workbook.xml", "zip")])?,
            "requires_expansion",
        ),
        (double, "ambiguous"),
        (encrypted, "encrypted"),
    ] {
        let mut l = Lab::new(false).await?;
        let c = synthetic_command(&raw);
        let r = l
            .exchange(packet(&c, false), Some(raw), Cut::None, false)
            .await?;
        assert_eq!(r["error"], reason);
        clean(&mut l).await?;
    }
    Ok(())
}
#[tokio::test]
async fn uncertain_commit() -> Result<()> {
    for cut in [Cut::BeforeCommit, Cut::AfterCommit] {
        let mut l = Lab::new(false).await?;
        let c = command(true);
        let r = l.deliver(&c, cut, false).await?;
        assert_eq!(r["error"], "UnknownCommit");
        l.reconnect().await?;
        let lookup = l.deliver(&c, Cut::None, true).await?;
        if cut == Cut::BeforeCommit {
            assert_eq!(lookup["data"]["state"], "absent");
            clean(&mut l).await?;
            l.accept(true).await?;
        } else {
            assert_eq!(lookup["data"]["state"], "accepted");
            assert_eq!(
                serde_json::from_value::<Accepted>(lookup["data"].clone())?,
                l.accept(true).await?
            );
        }
        assert_eq!(l.count("SELECT count(*) FROM lib_revision").await?, 1);
    }
    Ok(())
}
#[tokio::test]
async fn parallel_and_conflict() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let (a, b) = tokio::join!(l.accept(true), l.accept(true));
    assert_eq!(a?, b?);
    assert_eq!(
        l.count("SELECT count(*) FROM wrk_event WHERE kind='revision.added'")
            .await?,
        1
    );
    let mut c = command(true);
    c.origin[0].ordinal = 4;
    assert_eq!(l.deliver(&c, Cut::None, false).await?["error"], "Conflict");
    let mut c = command(true);
    let data = synthetic("<sheetData/>")?;
    c.sha = hash(&data);
    c.bytes = data.len() as u64;
    assert_eq!(
        l.exchange(packet(&c, false), Some(data), Cut::None, false)
            .await?["error"],
        "Conflict"
    );
    l.revoke().await?;
    assert_eq!(
        l.deliver(&command(true), Cut::None, false).await?["error"],
        "Denied"
    );
    Ok(())
}

#[tokio::test]
async fn enospc() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let original = l.files.root.clone();
    l.files.root = std::env::var("FS_FULL")?.into();
    let err = std::fs::write(l.files.root.join("check"), vec![1u8; 8192]).unwrap_err();
    assert_eq!(err.raw_os_error(), Some(libc::ENOSPC));
    std::fs::remove_file(l.files.root.join("check"))?;
    let reply = l.deliver(&command(false), Cut::None, false).await?;
    assert_eq!(reply["error"], "Limit");
    assert_eq!(std::fs::read_dir(&l.files.root)?.count(), 0);
    assert_eq!(
        l.count("SELECT allocated FROM lib_resource_pool WHERE pool='lab'")
            .await?,
        0
    );
    assert_eq!(
        l.count("SELECT count(*) FROM lib_allocation WHERE released_by IS NOT NULL")
            .await?,
        1
    );
    clean(&mut l).await?;
    l.files.root = original;
    let scratch = l.worker.work.clone();
    l.worker.work = std::env::var("FS_FULL")?.into();
    assert_eq!(
        l.deliver(&command(false), Cut::None, false)
            .await
            .unwrap_err()
            .to_string(),
        "Limit"
    );
    // Simulate scratch running out between readiness and the probe of staged bytes.
    let mut db = fasynthes_pg::Ingress {
        source: "lab".into(),
        coordinator: fasynthes_pg::connect(&l.socket, &l.fs, "coordinator").await?,
        ingress: fasynthes_pg::connect(&l.socket, &l.fs, "ingress").await?,
        cut: Cut::None,
    };
    let err = fasynthes_core::ingest(
        &mut db,
        &l.gate,
        &l.files,
        &l.worker,
        &command(false),
        &mut &book()?[..],
    )
    .await
    .unwrap_err();
    assert_eq!(err.to_string(), "Limit");
    assert_eq!(
        l.count("SELECT count(*) FROM lib_allocation WHERE released_by IS NOT NULL")
            .await?,
        2
    );
    clean(&mut l).await?;
    assert_eq!(
        l.count("SELECT allocated FROM lib_resource_pool WHERE pool='lab'")
            .await?,
        0
    );
    assert_eq!(std::fs::read_dir(&l.files.root)?.count(), 0);
    l.worker.work = scratch;
    l.accept(false).await?;
    assert_eq!(
        l.count("SELECT allocated FROM lib_resource_pool WHERE pool='lab'")
            .await?,
        7051
    );
    Ok(())
}

#[tokio::test]
async fn scoped_denials_and_prefix_replay() -> Result<()> {
    use fasynthes_pg::revocation::reconcile;
    let mut l = Lab::new(false).await?;
    let mut c = command(true);
    c.origin[0].id = "other".into();
    c.origin[0].version = "0042".into();
    l.deliver(&c, Cut::None, false).await?;
    let a = l.build(false, false).await?;
    for owner in ["other", "lab"] {
        let d = Denial(format!("{owner}/document/other/0042"));
        l.gate.revoke(&d)?;
        l.gate.revoke(&d)?;
        let log = l.gate.entries()?;
        reconcile(&mut l.db, &log).await?;
        reconcile(&mut l.db, &log).await?;
        let status = l.deliver(&c, Cut::None, true).await?;
        assert_eq!(status["error"] == "Denied", owner == "lab");
        l.cell(false, &a).await?;
    }
    assert!(reconcile(&mut l.db, &[]).await.is_err());
    assert_eq!(
        l.count("SELECT count(*) FROM wrk_event WHERE kind='revision.revoked'")
            .await?,
        1
    );
    Ok(())
}

async fn host_read(l: &Lab, r: &Accepted, query: Value) -> Result<Value> {
    use fasynthes_pg::{Ingress, connect};
    let mut db = Ingress {
        source: "lab".into(),
        cut: Cut::None,
        coordinator: connect(&l.socket, &l.fs, "coordinator").await?,
        ingress: connect(&l.socket, &l.fs, "ingress").await?,
    };
    let mut receipt = json!(r);
    receipt["state"] = json!("accepted");
    let req =
        json!({"v":1,"id":"read","op":"host.read","payload":{"receipt":receipt,"query":query}});
    let schema = serde_json::from_str(include_str!("../../../schemas/host/v1/host-read.json"))?;
    assert!(jsonschema::is_valid(&schema, &req));
    let (a, mut b) = UnixStream::pair()?;
    host::control(&mut b, 1, &host::read::hello())?;
    host::control(&mut b, 1, &req)?;
    host::serve(
        a,
        unsafe { libc::getuid() },
        &mut db,
        &l.gate,
        &l.files,
        &l.worker,
    )
    .await?;
    let _hello = host::frame(&mut b, 4)?;
    let result = serde_json::from_slice(&host::frame(&mut b, 4)?)?;
    assert!(jsonschema::is_valid(&schema, &result));
    Ok(result)
}

#[tokio::test]
async fn read_receipts_and_partial_inventory() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let r = l.accept(false).await?;
    let start = json!({"page":{"limit":5}});
    assert_eq!(
        host_read(&l, &r, start.clone()).await?["data"],
        json!({"state":"pending"})
    );
    let a = l.build(false, true).await?;
    let mut other = command(false);
    other.delivery_key = "another".into();
    let r2: Accepted =
        serde_json::from_value(l.deliver(&other, Cut::None, false).await?["data"].clone())?;
    assert_eq!(r.rev, r2.rev);
    assert_ne!(r.request_sha, r2.request_sha);
    let first = host_read(&l, &r2, start.clone()).await?;
    assert_eq!(first["data"]["inventory"], "partial");
    assert_eq!(first["data"]["reason"], "unknown_tail");
    assert_eq!(first["data"]["expected"], Value::Null);
    let next = json!({"page":{"limit":5,"after":first["data"]["next"]}});
    assert_eq!(host_read(&l, &r, next.clone()).await?["error"], "Denied");
    assert_eq!(
        host_read(&l, &r2, next.clone()).await?["data"]["snap"],
        a.snap
    );
    let point = json!({"address":a});
    assert_eq!(
        host_read(&l, &r, point.clone()).await?["data"]["item"]["value"]["cache"]["lexeme"],
        "600"
    );
    std::fs::write(l.gate.0.join("restricted"), "row3\n")?;
    for q in [start, next, point] {
        assert_eq!(host_read(&l, &r2, q).await?["error"], "Denied");
    }
    Ok(())
}

#[tokio::test]
async fn read_pins_snapshot_and_honors_dispute() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let r = l.accept(false).await?;
    let a = l.build(false, false).await?;
    let start = json!({"page":{"limit":1}});
    let first = host_read(&l, &r, start.clone()).await?;
    let next = json!({"page":{"limit":1,"after":first["data"]["next"]}});
    let point = json!({"address":a});
    let old_page = host_read(&l, &r, next.clone()).await?;
    let old_cell = host_read(&l, &r, point.clone()).await?;
    assert_eq!(old_page["data"]["snap"], a.snap);
    assert_eq!(old_cell["data"]["snap"], a.snap);
    sqlx::query("INSERT INTO lib_snapshot(snap,rev,reader,build_key,state,inventory)
        SELECT 'replacement',rev,reader,sha256('replacement'),'building','unknown' FROM lib_snapshot WHERE snap=$1")
        .bind(&a.snap).execute(&mut l.db).await?;
    sqlx::raw_sql(
        "INSERT INTO lib_part(snap,part,ordinal,locator,acl,state,reason,blocks,proof)
        VALUES('replacement','other',0,'{}','acl','gap','synthetic',0,sha256('gap'));
        SELECT seal(1,'replacement',sha256('replacement'),sha256('inv'),1)",
    )
    .execute(&mut l.db)
    .await?;
    sqlx::query("SELECT promote(1,$1,'replacement',$2)")
        .bind(&r.rev)
        .bind(&a.snap)
        .execute(&mut l.db)
        .await?;
    let current = host_read(&l, &r, start.clone()).await?;
    assert_eq!(current["data"]["snap"], "replacement");
    assert_eq!(current["data"]["part"]["reason"], "synthetic");
    assert_eq!(current["data"]["items"], json!([]));
    assert_eq!(current["data"]["next"], Value::Null);
    assert_eq!(host_read(&l, &r, next.clone()).await?, old_page);
    assert_eq!(host_read(&l, &r, point.clone()).await?, old_cell);
    sqlx::query("SELECT report_issue(1,'issue','operator','cmd',$1,'*','reader',sha256('report'))")
        .bind(&a.snap)
        .execute(&mut l.db)
        .await?;
    for q in [next, point] {
        assert_eq!(host_read(&l, &r, q).await?["error"], "Denied");
    }
    assert_eq!(host_read(&l, &r, start).await?, current);
    Ok(())
}

#[tokio::test]
async fn read_interrupted_snapshot() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let r = l.accept(false).await?;
    let start = json!({"page":{"limit":1}});
    sqlx::query(
        "INSERT INTO lib_snapshot(snap,rev,reader,build_key,state,inventory)
        SELECT 'interrupted',$1,spec,sha256('interrupted'),'building','unknown'
        FROM lib_handler WHERE kind='reader' AND status='enabled' LIMIT 1",
    )
    .bind(&r.rev)
    .execute(&mut l.db)
    .await?;
    assert_eq!(
        host_read(&l, &r, start.clone()).await?["data"],
        json!({"state":"pending"})
    );
    fasynthes_pg::queue::interrupted(&mut l.db, &r.rev, "reader_failed").await?;
    assert_eq!(
        host_read(&l, &r, start).await?["data"],
        json!({"state":"failed","reason":"reader_failed"})
    );
    Ok(())
}
