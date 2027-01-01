mod support;
use anyhow::Result;
use serde_json::{Value, json};
use std::os::unix::net::UnixStream;
use support::*;
use unidock_io::host;
use unidock_model::*;
use unidock_pg::Cut;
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
    let mut db = unidock_pg::Ingress {
        source: "lab".into(),
        coordinator: unidock_pg::connect(&l.socket, &l.fs, "coordinator").await?,
        ingress: unidock_pg::connect(&l.socket, &l.fs, "ingress").await?,
        cut: Cut::None,
    };
    let err = unidock_core::ingest(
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
    use unidock_pg::revocation::reconcile;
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
    use unidock_pg::{Ingress, connect};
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
    unidock_pg::queue::interrupted(&mut l.db, &r.rev, "reader_failed").await?;
    assert_eq!(
        host_read(&l, &r, start).await?["data"],
        json!({"state":"failed","reason":"reader_failed"})
    );
    Ok(())
}

#[tokio::test]
async fn python_unix_socket_transport_handshake_and_size_limit() -> Result<()> {
    use std::os::unix::net::UnixListener;
    use std::process::Command;
    use unidock_pg::{Ingress, connect, ready};

    let l = Lab::new(false).await?;
    let mut admin = connect(&l.socket, &l.fs, "coordinator").await?;
    sqlx::query("UPDATE lib_resource_pool SET capacity=$1 WHERE pool='lab'")
        .bind((32i64) << 20)
        .execute(&mut admin)
        .await?;
    let sock_path = l.tmp.path().join("ipc").join("py-unix.sock");
    let listener = UnixListener::bind(&sock_path)?;
    let sock_for_py = sock_path.clone();
    let fixture = std::env::var("FS_FIXTURE")?;
    let repo_root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let py = std::thread::spawn(move || {
        let script = r#"
import hashlib, json, sys
from pathlib import Path
from adapters.host.sdk.unix_transport import MAX_INGEST_BYTES, UnixSocketTransport
from adapters.host.sdk.manifest import IngestManifestBuilder
from adapters.host.sdk.errors import SchemaError, TransportLostError

sock, fix = sys.argv[1], sys.argv[2]
assert MAX_INGEST_BYTES == (12 << 20), MAX_INGEST_BYTES
t = UnixSocketTransport(sock, source="lab", timeout_s=20.0)
b = IngestManifestBuilder()

# 1. Valid workbook (<= 12 MiB)
m1, d1 = b.build_direct(Path(fix).read_bytes(), object_key="py_ok", delivery_key="py_ok")
r1 = t.ingest(m1, d1)
assert r1["status"] == "ok" and r1["data"]["state"] == "accepted", r1

# 2. Exact 12 MiB text payload
d2 = b"a" * (12 << 20)
m2, _ = b.build_direct(d2, object_key="py_12m", delivery_key="py_12m")
r2 = t.ingest(m2, d2)
assert r2["status"] == "ok" and r2["data"]["state"] == "accepted", r2

# 3. 12 MiB + 1 byte -> clean Limit refusal (no BrokenPipeError)
d3 = b"a" * ((12 << 20) + 1)
m3, _ = b.build_direct(d3, object_key="py_over", delivery_key="py_over")
r3 = t.ingest(m3, d3)
assert r3["status"] == "error" and r3["error"] == "Limit", r3

# 4. Mismatched handshake max_bytes=16 MiB rejected by server
bad_t = UnixSocketTransport(sock, source="lab", timeout_s=10.0, max_bytes=(16 << 20))
try:
    bad_t.status(m1)
    raise AssertionError("expected handshake failure for 16 MiB")
except (SchemaError, TransportLostError):
    pass
# 5. The same Limit code covers storage and document limits for a legacy client.
# A negotiated client receives the precise reason from the PostgreSQL allocator.
detailed = UnixSocketTransport(sock, source="lab", timeout_s=10.0, error_details=True)
quota, data = b.build_direct(b"synthetic", object_key="py_quota", delivery_key="py_quota")
r5 = detailed.ingest(quota, data)
assert "error_details" not in r3
assert r5["status"] == "error" and r5["error"] == "Limit", r5
assert r5["error_details"]["reason"] == "capacity_exhausted", r5
assert r5["error_details"]["retryable"] is False, r5
print("PY_UNIX_OK")
"#;
        Command::new("python3")
            .args(["-B", "-c", script])
            .arg(&sock_for_py)
            .arg(&fixture)
            .current_dir(&repo_root)
            .output()
    });

    for idx in 0..5 {
        let (stream, _) = listener.accept()?;
        if idx == 4 {
            sqlx::query("UPDATE lib_resource_pool SET capacity=allocated WHERE pool='lab'")
                .execute(&mut admin)
                .await?;
        }
        let mut db = Ingress {
            source: "lab".into(),
            coordinator: connect(&l.socket, &l.fs, "coordinator").await?,
            ingress: connect(&l.socket, &l.fs, "ingress").await?,
            cut: Cut::None,
        };
        ready(&mut db.coordinator, l.gate.barrier()?, &l.worker.ready()?).await?;
        let res = host::serve(
            stream,
            unsafe { libc::getuid() },
            &mut db,
            &l.gate,
            &l.files,
            &l.worker,
        )
        .await;
        if idx != 3 {
            res?;
        } else {
            assert!(res.is_err(), "mismatched handshake must fail");
        }
    }

    let out = py.join().unwrap()?;
    assert!(
        out.status.success(),
        "stdout={}\nstderr={}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    assert!(String::from_utf8_lossy(&out.stdout).contains("PY_UNIX_OK"));
    Ok(())
}

#[tokio::test]
async fn atomic_revoke_keeps_unrelated_documents_available() -> Result<()> {
    use unidock_io::{policy_client::Policy, record};

    let mut l = Lab::new(false).await?;
    let journal_dir = l.tmp.path().join("journal");
    std::fs::create_dir_all(&journal_dir)?;
    record(&journal_dir.join("denials"), b"")?;

    let revoked_r = l.accept(true).await?;
    let direct_r = l.accept(false).await?;
    l.build(false, false).await?;

    let denial = Denial("lab/document/17/51".into());
    let auth_dir = l.gate.0.clone();
    let (epoch, _) =
        unidock_cli::revoke_and_reconcile(&mut l.db, &auth_dir, &journal_dir, &denial, |d| {
            Policy::local(auth_dir.clone()).revoke(d)
        })
        .await?;

    // Authority, journal, and PG lib_gate advance together without a manual second reconcile.
    let auth_b = Policy::local(auth_dir.clone()).barrier()?;
    let jour_b = Policy::local(journal_dir.clone()).barrier()?;
    assert_eq!(epoch, 2);
    assert_eq!(auth_b, jour_b);
    unidock_pg::ready(&mut l.db, auth_b, &l.worker.ready()?).await?;

    // Revoked document is denied.
    assert_eq!(
        l.deliver(&command(true), Cut::None, true).await?["error"],
        "Denied"
    );
    assert_eq!(
        host_read(&l, &revoked_r, json!({"page":{"limit":1}})).await?["error"],
        "Denied"
    );

    // Unrelated existing document and brand-new ingest stay available immediately.
    let direct_page = host_read(&l, &direct_r, json!({"page":{"limit":1}})).await?;
    assert_eq!(direct_page["status"], "ok");
    assert_eq!(direct_page["data"]["state"], "page");

    let new_data = synthetic("<sheetData/>")?;
    let mut new_cmd = synthetic_command(&new_data);
    new_cmd.delivery_key = "k3".into();
    new_cmd.external.object_key = "doc3".into();
    let new_reply = l
        .exchange(packet(&new_cmd, false), Some(new_data), Cut::None, false)
        .await?;
    assert_eq!(new_reply["status"], "ok");
    assert_eq!(new_reply["data"]["state"], "accepted");
    Ok(())
}

#[tokio::test]
async fn read_rebuild_changes_only_fresh_reads() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let receipt = l.accept(false).await?;
    let old = l.build(false, false).await?;
    let first = json!({"page":{"limit":1}});
    let before = host_read(&l, &receipt, first.clone()).await?;
    let next = json!({"page":{"limit":1,"after":before["data"]["next"]}});
    let old_page = host_read(&l, &receipt, next.clone()).await?;
    let point = json!({"address":old});
    let old_cell = host_read(&l, &receipt, point.clone()).await?;
    let spec = unidock_cli::reader_spec(&l.worker)?;
    let mut args = vec![
        "sealed".to_string(),
        "doc".to_string(),
        receipt.doc.clone(),
        "1".into(),
    ];
    let preview = unidock_pg::rebuild::command(&mut l.db, &l.gate, &spec, &args).await?;
    args.extend(["--apply".into(), preview["ticket"].as_str().unwrap().into()]);
    unidock_pg::rebuild::command(&mut l.db, &l.gate, &spec, &args).await?;
    assert_eq!(host_read(&l, &receipt, first.clone()).await?, before);
    let new = l.build(false, false).await?;
    let after = host_read(&l, &receipt, first).await?;
    assert_ne!(old.snap, new.snap);
    assert_eq!(after["data"]["reader"], preview["target_reader"]);
    assert_eq!(after["data"]["snap"], new.snap);
    assert_eq!(host_read(&l, &receipt, next).await?, old_page);
    assert_eq!(host_read(&l, &receipt, point).await?, old_cell);
    Ok(())
}
