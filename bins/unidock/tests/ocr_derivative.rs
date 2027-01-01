#![cfg(all(feature = "lab", feature = "ocr-trial"))]
mod support;

use anyhow::Result;
use serde_json::{Value, json};
use std::cell::{Cell, RefCell};
use support::{Lab, command, packet};
use unidock_cli::{
    OcrBuildPolicy, Runtime,
    ocr::{GuardedSend, OcrTransport, command_with},
    reader_spec,
};
use unidock_io::policy_client::Policy;
use unidock_model::{Accepted, Denial, Error, hash};
use unidock_pg::{Cut, blocks::BlockCodec, ocr::Page};

fn pdf() -> Result<Vec<u8>> {
    use std::fmt::Write;
    let mut pdf = String::from("%PDF-1.4\n");
    let mut xref = String::from("xref\n0 5\n0000000000 65535 f \n");
    for (i, body) in [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << >> >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << >> >>",
    ]
    .iter()
    .enumerate()
    {
        writeln!(xref, "{:010} 00000 n ", pdf.len())?;
        writeln!(pdf, "{} 0 obj\n{body}\nendobj", i + 1)?;
    }
    let size = pdf.len();
    writeln!(
        pdf,
        "{xref}trailer\n<< /Size 5 /Root 1 0 R >>\nstartxref\n{size}\n%%EOF"
    )?;
    Ok(pdf.into_bytes())
}

const ENABLED: OcrBuildPolicy = OcrBuildPolicy {
    enabled: Some(true),
    max_pages: Some(2),
    max_input_bytes: Some(1024 * 1024),
};

async fn seal(lab: &mut Lab) -> Result<String> {
    let source = pdf()?;
    let mut c = command(true);
    c.sha = hash(&source);
    c.bytes = source.len() as u64;
    let response: Value = lab
        .exchange(packet(&c, false), Some(source), Cut::None, false)
        .await?;
    anyhow::ensure!(response["status"] == "ok", "ingest with trial PDF reader");
    let r: Accepted = serde_json::from_value(response["data"].clone())?;
    Runtime {
        db: &mut lab.db,
        policy: &lab.gate,
        files: &lab.files,
        worker: &lab.worker,
    }
    .build_with_options(&c, &r, false, BlockCodec::Json1, ENABLED)
    .await
}

#[tokio::test]
async fn sealed_structure_is_independent_of_method_and_socket() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    anyhow::ensure!(
        reader_spec(&lab.worker)? == lab.worker.ready()?,
        "method changes reader identity"
    );
    seal(&mut lab).await?;
    assert_eq!(lab.count("SELECT count(*) FROM lib_part").await?, 2);
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_snapshot WHERE state='sealed' AND expected=2")
            .await?,
        1
    );
    Ok(())
}

#[tokio::test]
async fn structural_access_obeys_the_trial_switch_and_user_permissions() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let snap = seal(&mut lab).await?;
    let (page, permit) = Page::open(&mut lab.db, &lab.gate, &snap, 2, "read").await?;
    page.check(&permit)?;
    assert_eq!(page.item["address"]["part"], "part2");
    assert_eq!(page.item["address"]["ref"], "part2-row1");
    assert_eq!(page.item["address"]["snap"], snap);
    assert_eq!(page.item["value"]["page"], 2);
    drop(permit);
    let engine = Engine::default();
    let args = ["run".to_owned(), snap.clone(), "1".to_owned()];
    for enabled in [None, Some(false)] {
        let config = OcrBuildPolicy { enabled, ..ENABLED };
        let result = command_with(
            &mut lab.db,
            &lab.gate,
            &lab.files,
            config,
            &args,
            &engine,
            |_| panic!("disabled trial emitted a reply"),
        )
        .await;
        assert_eq!(
            Error::from_anyhow(&result.unwrap_err()),
            Some(Error::Configuration)
        );
    }
    std::fs::write(lab.gate.0.join("restricted"), b"part2-row1\n")?;
    let err = execute(&mut lab, &engine, &["run", &snap, "1"])
        .await
        .unwrap_err();
    assert_eq!(Error::from_anyhow(&err), Some(Error::Denied));
    assert_eq!(engine.calls.get(), 0);
    Ok(())
}

#[derive(Default)]
struct Engine {
    calls: Cell<usize>,
    last: RefCell<Vec<u8>>,
    revoke: Option<Policy>,
    native: bool,
}

impl OcrTransport for Engine {
    fn request_raw(
        &self,
        req: &Value,
        bytes: &[u8],
        send: &mut GuardedSend<'_>,
    ) -> Result<Vec<u8>> {
        send(&mut |_| {
            anyhow::ensure!(req["sha"] == hash(bytes) && req["bytes"] == bytes.len());
            self.calls.set(self.calls.get() + 1);
            Ok(())
        })?;
        if let Some(policy) = &self.revoke {
            policy.revoke(&Denial("document/17/51".into()))?;
        }
        let call = self.calls.get();
        if call == 1 {
            anyhow::bail!("offline");
        }
        let mut records = vec![
            json!({"kind":"region","crop":[],"unit":"1","engine":"test","weights":"test","object":req["object"],"rotate":req["rotate"],
                                       "profiles":{"ocr":{}},"gaps":[]}),
        ];
        for i in 0..130 {
            records.push(
                json!({"kind":"word","px":[],"confidence":0.95,"profile":"ocr","text":format!("answer-{call}-{i}"),
                               "pdf_mpt":[[0,0],[1,0],[1,1],[0,1]]}),
            );
        }
        if self.native {
            records.push(json!({"kind":"native","layer":"hidden","text":"private","number":1}));
            records.push(json!({"kind":"native","layer":"ambiguous","text":"private","number":2}));
            records.push(json!({"kind":"native","layer":"visible","text":"private","number":3}));
        }
        let mut response = serde_json::to_vec(&json!({"request":req,"records":records}))?;
        if call == 2 {
            response.pop();
        }
        *self.last.borrow_mut() = response.clone();
        Ok(response)
    }
}

async fn execute(lab: &mut Lab, engine: &Engine, args: &[&str]) -> Result<Value> {
    let args: Vec<_> = args.iter().map(|s| s.to_string()).collect();
    let mut result = Value::Null;
    command_with(
        &mut lab.db,
        &lab.gate,
        &lab.files,
        ENABLED,
        &args,
        engine,
        |v| {
            result = v.clone();
            Ok(())
        },
    )
    .await?;
    Ok(result)
}

#[tokio::test]
async fn retry_only_incomplete_pages_and_read_committed_reply_after_restart() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let snap = seal(&mut lab).await?;
    let engine = Engine::default();
    let run = ["run", &snap, "1"];
    let meta = execute(&mut lab, &engine, &["list", &snap, "1"]).await?;
    let method = meta["method"].as_str().unwrap();
    let read = ["read", &snap, "1", method];
    assert_eq!(meta["versions"], json!([]));
    let address = &meta["address"];
    assert_eq!(address["part"], "part1");
    assert_eq!(address["selector"], json!({"kind":"record","path":["1"]}));
    for n in 1..=2 {
        let failed = execute(&mut lab, &engine, &run).await?;
        assert_eq!(failed["state"], "unavailable");
        assert_eq!(failed["reason"], "ocr_unavailable");
        assert_eq!(failed["attempt"], n);
        assert!(failed["sha256"].is_null());
        assert_eq!(execute(&mut lab, &engine, &read).await?, failed);
    }
    let status = execute(&mut lab, &engine, &run).await?;
    assert_eq!(status["state"], "done");
    assert_eq!(status["reason"], "ocr_unverified");
    assert_eq!(status["quality"], "silver");
    assert_eq!(status["sha256"], hash(&*engine.last.borrow()));
    lab.reconnect().await?;
    assert_eq!(execute(&mut lab, &engine, &run).await?, status);
    assert_eq!(engine.calls.get(), 3);
    let first = execute(&mut lab, &engine, &read).await?;
    let second = execute(&mut lab, &engine, &["read", &snap, "1", method, "129"]).await?;
    assert_eq!(first["address"], *address);
    assert_eq!(first["items"][0]["v"], 2);
    assert_eq!(first["next"], 129);
    assert_eq!(first["items"].as_array().unwrap().len(), 128);
    assert!(second["next"].is_null());
    assert_eq!(second["items"].as_array().unwrap().len(), 3);
    let found = execute(
        &mut lab,
        &engine,
        &["search", &snap, "1", method, "answer-3-129"],
    )
    .await?;
    assert_eq!(found["items"][0], second["items"][2]);
    assert_eq!(found["matched_layers"], json!({"131":"ocr"}));
    assert_eq!(found["method"], method);
    assert_eq!(found["address"], *address);
    assert!(
        execute(&mut lab, &engine, &["read", &snap, "2", method])
            .await
            .is_err()
    );
    assert_eq!(lab.count("SELECT count(*) FROM lib_part").await?, 2);
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_snapshot WHERE state='sealed'")
            .await?,
        1
    );
    lab.revoke().await?;
    for op in [
        &run[..],
        &read[..],
        &["search", &snap, "1", method, "answer"][..],
    ] {
        assert!(execute(&mut lab, &engine, op).await.is_err());
    }
    assert_eq!(engine.calls.get(), 3);
    Ok(())
}

#[tokio::test]
async fn revocation_after_send_discards_entire_reply() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let snap = seal(&mut lab).await?;
    let engine = Engine {
        calls: Cell::new(2),
        revoke: Some(lab.gate.clone()),
        ..Default::default()
    };
    let err = execute(&mut lab, &engine, &["run", &snap, "1"])
        .await
        .unwrap_err();
    assert_eq!(Error::from_anyhow(&err), Some(Error::Denied));
    assert_eq!(engine.calls.get(), 3);
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_ocr_page WHERE state='pending' AND reply IS NULL")
            .await?,
        1
    );
    Ok(())
}

#[tokio::test]
async fn earlier_method_remains_addressable_and_interrupted_attempt_is_fenced() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let snap = seal(&mut lab).await?;
    let engine = Engine {
        calls: Cell::new(2),
        ..Default::default()
    };
    let status = execute(&mut lab, &engine, &["run", &snap, "2"]).await?;
    let old_method = hash("earlier-trial-method");
    let (page, p) = Page::open(&mut lab.db, &lab.gate, &snap, 2, "build").await?;
    let lost = page.begin(&mut lab.db, &p, &old_method).await?.unwrap();
    let pending = execute(&mut lab, &engine, &["read", &snap, "2", &old_method]).await?;
    assert_eq!(pending["state"], "pending");
    let retry = page.begin(&mut lab.db, &p, &old_method).await?.unwrap();
    let mut reply: Value = serde_json::from_slice(&engine.last.borrow())?;
    reply["request"]["method"] = json!(old_method);
    reply["request"]["wire_version"] = json!(1);
    reply["records"][1]["text"] = json!("previous");
    let raw = serde_json::to_vec(&reply)?;
    let err = page
        .finish(&mut lab.db, &p, lost, "ocr_unverified", Some(&raw))
        .await
        .unwrap_err();
    assert_eq!(Error::from_anyhow(&err), Some(Error::Conflict));
    page.finish(&mut lab.db, &p, retry, "ocr_unverified", Some(&raw))
        .await?;
    drop(p);
    let list = execute(&mut lab, &engine, &["list", &snap, "2"]).await?;
    assert_eq!(list["versions"].as_array().unwrap().len(), 2);
    let current = status["method"].as_str().unwrap();
    let found = execute(
        &mut lab,
        &engine,
        &["search", &snap, "2", &old_method, "previous"],
    )
    .await?;
    let fresh = execute(
        &mut lab,
        &engine,
        &["search", &snap, "2", current, "previous"],
    )
    .await?;
    assert_eq!(found["address"], fresh["address"]);
    assert_eq!(found["items"][0]["method"], old_method);
    assert_eq!(found["items"][0]["v"], 1);
    assert_eq!(found["items"][0]["observation"]["text"], "previous");
    assert_eq!(fresh["items"], json!([]));
    assert_eq!(fresh["method"], current);
    Ok(())
}

#[tokio::test]
async fn hidden_native_remains_in_raw_read_and_publication_requires_authorized_writers()
-> Result<()> {
    let mut lab = Lab::new(false).await?;
    let snap = seal(&mut lab).await?;
    let engine = Engine {
        calls: Cell::new(2),
        native: true,
        ..Default::default()
    };
    let status = execute(&mut lab, &engine, &["run", &snap, "1"]).await?;
    let method = status["method"].as_str().unwrap();
    let raw = execute(&mut lab, &engine, &["read", &snap, "1", method, "132"]).await?;
    assert_eq!(raw["items"].as_array().unwrap().len(), 3);
    assert_eq!(raw["items"][0]["observation"]["layer"], "hidden");
    let found = execute(
        &mut lab,
        &engine,
        &["search", &snap, "1", method, "private"],
    )
    .await?;
    assert_eq!(found["items"], json!([]));
    assert_eq!(found["matched_layers"], json!({}));
    for sql in [
        "UPDATE lib_ocr_page SET reply=NULL",
        "DELETE FROM lib_ocr_page",
        "SELECT fs.lock_ocr_page(1,snap,ref) FROM lib_ocr_page",
        "SELECT fs.begin_ocr_page(2,snap,ref,method) FROM lib_ocr_page",
        "SELECT fs.begin_ocr_page(1,snap,'part1-row2',method) FROM lib_ocr_page",
    ] {
        assert!(sqlx::query(sql).execute(&mut lab.db).await.is_err());
    }
    assert_eq!(
        lab.count("SELECT count(*) FROM lib_ocr_page WHERE state='done' AND proof=sha256(reply)")
            .await?,
        1
    );
    lab.revoke().await?;
    assert_eq!(lab.count("SELECT count(*) FROM lib_ocr_page").await?, 0);
    Ok(())
}
