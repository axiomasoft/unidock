use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{
    io::{Read, Write},
    path::PathBuf,
    process::{ChildStdin, ChildStdout},
};
use unidock_core::Probe;
use unidock_model::*;
use unidock_reader_api::*;
#[derive(Clone)]
pub struct Worker {
    pub path: PathBuf,
    pub binary: String,
    pub work: PathBuf,
}
pub struct Session {
    guard: unidock_process::ReaderGuard,
    input: ChildStdin,
    output: ChildStdout,
    hello: Value,
}
impl Worker {
    pub fn start(&self) -> Result<Session> {
        let (input, output, guard) = unidock_process::spawn_guarded(
            &self.path,
            &self.binary,
            &self.work,
            unidock_process::CgroupLimits::default(),
        )?;
        let h = hello(&self.binary, &crate::nonce()?);
        let mut s = Session {
            input,
            output,
            guard,
            hello: h,
        };
        // An early scratch refusal may race the hello write on a closed pipe.
        let sent = s.guard.active_io(|| write(&mut s.input, &s.hello));
        let reply = s.frame()?;
        ensure!(
            reply != json!({"op":"unavailable","reason":"scratch"}),
            Error::Limit
        );
        sent?;
        ensure!(reply == s.hello, Error::Unavailable);
        Ok(s)
    }
    /// Probe an isolated worker without opening a document or changing the manifest.
    pub fn isolation(&self) -> Result<Value> {
        use unidock_process::CgroupMode;
        let mut session = self.start()?;
        let mode = match session.guard.mode() {
            CgroupMode::V2 { .. } => "v2",
            CgroupMode::ProcessGroupFallback { .. } => "process_group_fallback",
        };
        session.send(&json!({"op":"isolation"}))?;
        let reply = session.frame()?;
        session.finish()?;
        let abi = reply.get("landlock_abi").context(Error::Unavailable)?;
        ensure!(
            abi.is_null() || abi.as_u64().is_some_and(|v| v > 0),
            Error::Unavailable
        );
        Ok(json!({
            "cgroup":mode, "landlock_abi":abi,
            "landlock":if abi.is_null() { "unsupported" } else { "applied" },
            "degraded":mode != "v2" || abi.is_null()
        }))
    }

    pub fn ready(&self) -> Result<Value> {
        let mut s = self.start()?;
        s.send(&json!({"op":"stop"}))?;
        s.finish()?;
        Ok(manifest(&self.binary))
    }
}
fn validate_probe(value: &Value) -> Result<()> {
    static SCHEMA: std::sync::OnceLock<jsonschema::Validator> = std::sync::OnceLock::new();
    let schema = SCHEMA.get_or_init(|| {
        jsonschema::validator_for(
            &serde_json::from_str(include_str!("../../../schemas/reader/v1/probe.json"))
                .expect("probe schema"),
        )
        .expect("validator")
    });
    ensure!(schema.is_valid(value), "SchemaMismatch");
    Ok(())
}
fn validate_stream(value: &Value) -> Result<()> {
    static SCHEMA: std::sync::OnceLock<jsonschema::Validator> = std::sync::OnceLock::new();
    let schema = SCHEMA.get_or_init(|| {
        jsonschema::validator_for(
            &serde_json::from_str(include_str!("../../../schemas/reader/v1/stream.json"))
                .expect("stream schema"),
        )
        .expect("validator")
    });
    ensure!(schema.is_valid(value), "SchemaMismatch");
    Ok(())
}
impl Session {
    fn send(&mut self, message: &Value) -> Result<()> {
        self.guard.active_io(|| write(&mut self.input, message))
    }

    fn frame(&mut self) -> Result<Value> {
        self.guard.active_io(|| read(&mut self.output))
    }

    pub fn begin(&mut self, b: &[u8], snapshot: Option<&str>) -> Result<()> {
        ensure!(b.len() <= MAX as usize, Error::Limit);
        let mut cmd = json!({"protocol":"reader/1","nonce":self.hello["nonce"],"spec":self.hello["spec"],"limits":limits(),"bytes":b.len(),"input_sha":hash(b),"op":"probe"});
        if let Some(snap) = snapshot {
            cmd["op"] = json!("inventory");
            cmd["snap"] = json!(snap);
        }
        if snapshot.is_none() {
            validate_probe(&cmd)?;
        } else {
            validate_stream(&cmd)?;
        }
        self.guard.active_io(|| {
            write(&mut self.input, &cmd)?;
            self.input.write_all(b)?;
            Ok(())
        })
    }
    pub fn lease(&mut self, snap: &str, input_sha: &str, part: &str, fence: i64) -> Result<()> {
        let cmd = json!({"op":"Begin","version":1,"spec":self.hello["spec"],"snap":snap,"input_sha":input_sha,"limits":limits(),"part":part,"fence":fence});
        validate_stream(&cmd)?;
        self.send(&cmd)?;
        // The coordinator validates the already committed prefix before the
        // next receive. CPU is still bounded if the child computes ahead.
        self.guard.waiting()
    }
    pub fn body(&mut self) -> Result<Value> {
        let body = self.frame()?;
        self.guard.waiting()?;
        Ok(body)
    }
    pub fn receive(&mut self) -> Result<Value> {
        let msg = self.frame()?;
        if matches!(
            msg["op"].as_str(),
            Some("Part" | "Checkpoint" | "Inventory" | "End")
        ) {
            self.guard.waiting()?;
        }
        validate_stream(&msg)?;
        Ok(msg)
    }
    pub fn resume(&mut self, layer: &str) -> Result<()> {
        self.send(&json!({"resume":layer}))
    }
    pub fn ack(&mut self, part: &str, n: i32) -> Result<()> {
        self.send(&json!({"ack":n,"part":part}))
    }
    pub fn finish(&mut self) -> Result<()> {
        let eof = self
            .guard
            .active_io(|| Ok(self.output.read(&mut [0])? == 0))?;
        let ok = self.guard.finish()?;
        ensure!(eof && ok, Error::Unavailable);
        Ok(())
    }
}
impl Probe for Worker {
    fn probe(&self, b: &[u8]) -> Result<Value> {
        let mut s = self.start()?;
        s.begin(b, None)?;
        let result = s.frame()?;
        validate_probe(&result)?;
        ensure!(
            result["op"] == "probe_result"
                && result["protocol"] == "reader/1"
                && result["nonce"] == s.hello["nonce"]
                && result["spec"] == s.hello["spec"]
                && result["evidence"].as_str().is_some_and(|s| s.len() == 64),
            Error::Unavailable
        );
        s.finish()?;
        Ok(result)
    }
}
