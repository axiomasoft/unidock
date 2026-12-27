#![allow(dead_code)]
mod simulator;
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use sqlx::{Executor, PgConnection, query_scalar};
use std::{
    env, fs,
    io::{Read, Write},
    os::unix::net::{UnixListener, UnixStream},
    path::{Path, PathBuf},
    sync::atomic::Ordering,
};
use tempfile::TempDir;
use unidock_core::PolicyGate;
use unidock_io::{Files, Worker, host, nonce, policy_client::Policy, record};
use unidock_model::*;
use unidock_pg::{Cut, Ingress, connect, ready, setup};
pub const SHA: &str = "8601f359eee37c8749abb9d19e8aabe9fcf7de23306dfa4ceb5bcf6cd16134f6";
pub fn book() -> Result<Vec<u8>> {
    let mut bytes = Vec::new();
    fs::File::open(env::var("FS_FIXTURE")?)?
        .take(7052)
        .read_to_end(&mut bytes)?;
    ensure!(
        bytes.len() == 7051 && hash(&bytes) == SHA,
        "MIX-XLSX-001 bytes/SHA mismatch"
    );
    Ok(bytes)
}
pub fn command(slot: bool) -> HostCommand {
    serde_json::from_value(json!({"v":1,"delivery_key":if slot{"k2"}else{"k1"},"external":{"kind":"document","object_key":"0042","version_key":"99","occurrence":if slot{"slot-A"}else{"direct"}},"version_no":1,"origin":if slot{json!([{"kind":"document","id":"17","version":"51","ordinal":3,"inventory":"list-8"}])}else{json!([])},"acl":"acl","bytes":7051,"sha":SHA})).unwrap()
}
pub use host::packet;
pub fn send(mut s: UnixStream, raw: &[u8], bytes: Option<&[u8]>, truncated: bool) -> Result<Value> {
    host::peer(&s, unsafe { libc::getuid() })?;
    host::handshake(&mut s)?;
    host::send(&mut s, 1, raw)?;
    if let Some(b) = bytes {
        for chunk in b.chunks(512) {
            if host::send(&mut s, 2, chunk).is_err() {
                break;
            }
        }
        if truncated {
            s.write_all(&[3, 0])?;
            s.shutdown(std::net::Shutdown::Write)?;
        } else {
            let _ = host::send(
                &mut s,
                3,
                &[b.len().to_be_bytes().as_slice(), &sha(b)].concat(),
            );
        }
    }
    let answer: Value = serde_json::from_slice(&host::frame(&mut s, 4)?)?;
    ensure!(
        answer["id"] == "send" || answer["status"] == "error",
        "correlation"
    );
    let schema = serde_json::from_str(include_str!(
        "../../../../schemas/host/v1/host-response.json"
    ))?;
    ensure!(jsonschema::is_valid(&schema, &answer), "response schema");
    Ok(answer)
}
pub struct Lab {
    pub tmp: TempDir,
    pub socket: PathBuf,
    pub fs: String,
    pub sink: String,
    pub space: String,
    pub db: PgConnection,
    pub worker: Worker,
    pub files: Files,
    pub gate: Policy,
}
impl Lab {
    pub async fn new(primary: bool) -> Result<Self> {
        let base = env::var_os("UNIDOCK_TEST_TMP")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from(concat!(env!("CARGO_MANIFEST_DIR"), "/../../target")));
        let tmp = tempfile::Builder::new().prefix("fs-").tempdir_in(base)?;
        let dir = tmp.path();
        for d in [
            "originals",
            "ipc",
            "scratch",
            "policy",
            "steps",
            "executor",
            "host",
        ] {
            use std::os::unix::fs::DirBuilderExt;
            fs::DirBuilder::new().mode(0o700).create(dir.join(d))?;
        }
        let gate = Policy::local(dir.join("policy"));
        record(&gate.0.join("denials"), b"")?;
        let socket = PathBuf::from(env::var("FS_SOCKET")?);
        let mut fs = "fs".to_owned();
        let mut sink = "recipient".to_owned();
        if !primary {
            let mut admin = connect(&socket, "postgres", "postgres").await?;
            // Names contain only a local random hexadecimal suffix. Never use host fields as identifiers.
            let suffix = nonce()?;
            for (name, roles) in [(&mut fs, "ingress,coordinator"), (&mut sink, "consumer")] {
                let base = name.clone();
                name.push_str(&suffix);
                admin
                    .execute(format!("CREATE DATABASE {name} TEMPLATE {base}_seed").as_str())
                    .await?;
                admin.execute(format!("REVOKE ALL ON DATABASE {name} FROM PUBLIC; GRANT CONNECT ON DATABASE {name} TO {roles}").as_str()).await?;
            }
        }
        let mut db = connect(&socket, &fs, "coordinator").await?;
        let path = Path::new(env!("CARGO_BIN_EXE_unidock")).with_file_name("reader-worker");
        let worker = Worker {
            binary: env::var("FS_READER_SHA")?,
            path,
            work: dir.join("scratch"),
        };
        let space = setup(&mut db, worker.ready()?, gate.barrier()?).await?;
        let files = Files {
            counter: None,
            root: dir.join("originals"),
            reads: Default::default(),
        };
        Ok(Self {
            tmp,
            socket,
            fs,
            sink,
            space,
            db,
            worker,
            files,
            gate,
        })
    }
    #[cfg(feature = "lab")]
    pub fn binary(&self) -> std::process::Command {
        let mut cmd = std::process::Command::new(env!("CARGO_BIN_EXE_unidock-lab-harness"));
        cmd.env_clear()
            .env("FS_HARNESS_DIR", self.tmp.path())
            .env("FS_SOCKET", &self.socket)
            .env("FS_DB", &self.fs)
            .env("FS_READER_SHA", &self.worker.binary);
        cmd
    }
    pub async fn reconnect(&mut self) -> Result<()> {
        self.db = connect(&self.socket, &self.fs, "coordinator").await?;
        ready(&mut self.db, self.gate.barrier()?, &self.worker.ready()?).await
    }
    pub fn counters(&self) -> (usize, usize) {
        (
            self.files.reads.load(Ordering::SeqCst),
            fs::read_dir(self.tmp.path().join("executor"))
                .unwrap()
                .count(),
        )
    }
    pub async fn exchange(
        &self,
        raw: Vec<u8>,
        bytes: Option<Vec<u8>>,
        cut: Cut,
        truncated: bool,
    ) -> Result<Value> {
        let mut db = Ingress {
            source: "lab".into(),
            coordinator: connect(&self.socket, &self.fs, "coordinator").await?,
            ingress: connect(&self.socket, &self.fs, "ingress").await?,
            cut,
        };
        ready(
            &mut db.coordinator,
            self.gate.barrier()?,
            &self.worker.ready()?,
        )
        .await?;
        let path = self.tmp.path().join("ipc").join(&nonce()?[..16]);
        let l = UnixListener::bind(&path)?;
        let sender = std::thread::spawn(move || {
            send(
                UnixStream::connect(path)?,
                &raw,
                bytes.as_deref(),
                truncated,
            )
        });
        host::serve(
            l.accept()?.0,
            unsafe { libc::getuid() },
            &mut db,
            &self.gate,
            &self.files,
            &self.worker,
        )
        .await?;
        sender.join().unwrap()
    }
    pub async fn deliver(&self, c: &HostCommand, cut: Cut, status: bool) -> Result<Value> {
        let host = self.tmp.path().join("host");
        let key = host.join(&c.delivery_key);
        let fp = hex::encode(c.fingerprint());
        let inventory = json!({"command":c,"request_sha":fp,"held":true});
        if !key.exists() {
            record(&key, inventory.to_string().as_bytes())?;
        }
        let answer = self
            .exchange(
                packet(c, status),
                if status { None } else { Some(book()?) },
                cut,
                false,
            )
            .await?;
        if answer["data"]["state"] == "accepted" {
            let stored: Value = serde_json::from_slice(&fs::read(&key)?)?;
            ensure!(
                stored["request_sha"] == fp
                    && answer["data"]["request_sha"] == fp
                    && answer["data"]["replica_alive"] == true,
                "ACK conflict"
            );
            let receipt =
                json!({"command":c,"held":false,"receipt":answer["data"],"request_sha":fp});
            let pending = host.join(nonce()?);
            record(&pending, receipt.to_string().as_bytes())?;
            fs::rename(pending, key)?;
            fs::File::open(host)?.sync_all()?;
        }
        Ok(answer)
    }
    pub async fn accept(&self, slot: bool) -> Result<Accepted> {
        let r = self.deliver(&command(slot), Cut::None, false).await?;
        ensure!(r["status"] == "ok", "ingest error {}", r["error"]);
        Ok(serde_json::from_value(r["data"].clone())?)
    }
    pub async fn count(&mut self, sql: &str) -> Result<i64> {
        Ok(query_scalar(sql).fetch_one(&mut self.db).await?)
    }
    pub async fn revoke(&mut self) -> Result<()> {
        self.gate.revoke(&Denial("document/17/51".into()))?;
        let (_, mark) = self.gate.barrier()?;
        sqlx::query("SELECT revoke_path(1,rev,'test',$1,$2) FROM host_refs WHERE origin @> '[{\"kind\":\"document\",\"id\":\"17\",\"version\":\"51\"}]'").bind(mark).bind(sha("deny51")).execute(&mut self.db).await?;
        Ok(())
    }
}
impl Lab {
    pub async fn build(&mut self, slot: bool, partial: bool) -> Result<Address> {
        let r = self.accept(slot).await?;
        let snap = unidock_cli::Runtime {
            db: &mut self.db,
            files: &self.files,
            worker: &self.worker,
            policy: &self.gate,
        }
        .build(&command(slot), &r, partial)
        .await?;
        Ok(Address {
            v: 1,
            space: self.space.clone(),
            rev: r.rev,
            snap,
            part: "sheet1".into(),
            anchor: "row3".into(),
            selector: Selector { cell: "F3".into() },
        })
    }
    pub async fn cell(&mut self, slot: bool, a: &Address) -> Result<Value> {
        let c = command(slot);
        unidock_pg::blocks::read(&mut self.db, &self.gate.require(&c, "read")?, &c, a).await
    }
}
impl Lab {
    pub fn simulator(&self) -> simulator::Simulator {
        simulator::Simulator {
            steps: self.tmp.path().join("steps"),
            executor: self.tmp.path().join("executor"),
        }
    }
    pub async fn task(&mut self, slot: bool) -> Result<unidock_pg::analysis::Task> {
        let a = self.build(slot, false).await?;
        let task = unidock_pg::analysis::plan(
            &mut self.db,
            command(slot),
            a,
            if slot { "remote" } else { "local" },
            &self.gate,
        )
        .await?;
        let schema = serde_json::from_str(include_str!("../../../../schemas/v1/task.json"))?;
        ensure!(jsonschema::is_valid(&schema, &task.plan), "task schema");
        Ok(task)
    }
    pub async fn balance(&mut self) -> Result<i64> {
        ensure!(self.count("SELECT count(*) FROM wrk_wallet WHERE remaining=ceiling+(SELECT sum(delta) FROM wrk_ledger)").await?==1,"ledger");
        self.count("SELECT remaining::bigint FROM wrk_wallet").await
    }
}
pub fn archive(entries: &[(&str, &str)]) -> Result<Vec<u8>> {
    let mut zip = zip::ZipWriter::new(std::io::Cursor::new(Vec::new()));
    for (name, body) in entries {
        zip.start_file(*name, zip::write::SimpleFileOptions::default())?;
        zip.write_all(body.as_bytes())?;
    }
    Ok(zip.finish()?.into_inner())
}
pub fn synthetic(sheet: &str) -> Result<Vec<u8>> {
    let rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
    let package = "http://schemas.openxmlformats.org/package/2006/relationships";
    let main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main";
    archive(&[
        (
            "[Content_Types].xml",
            r#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>"#,
        ),
        (
            "_rels/.rels",
            &format!(
                r#"<Relationships xmlns="{package}"><Relationship Id="r1" Target="xl/workbook.xml" Type="{rel}/officeDocument"/></Relationships>"#
            ),
        ),
        (
            "xl/workbook.xml",
            &format!(
                r#"<workbook xmlns="{main}" xmlns:r="{rel}"><sheets><sheet name="test" sheetId="1" r:id="r1"/></sheets></workbook>"#
            ),
        ),
        (
            "xl/_rels/workbook.xml.rels",
            &format!(
                r#"<Relationships xmlns="{package}"><Relationship Id="r1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="r2" Type="{rel}/sharedStrings" Target="sharedStrings.xml"/></Relationships>"#
            ),
        ),
        (
            "xl/sharedStrings.xml",
            &format!(r#"<sst xmlns="{main}"><si><t>test</t></si></sst>"#),
        ),
        (
            "xl/worksheets/sheet1.xml",
            &format!(r#"<worksheet xmlns="{main}">{sheet}</worksheet>"#),
        ),
    ])
}
pub fn synthetic_command(input: &[u8]) -> HostCommand {
    let mut c = command(false);
    c.delivery_key = "synthetic".into();
    c.external.object_key = "fixture".into();
    c.sha = hash(input);
    c.bytes = input.len() as u64;
    c
}
