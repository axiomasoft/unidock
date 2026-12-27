//! One direct delivery. Stream validated D18 pages so that even large books
//! need only one client process and one page of memory. No database access.
use super::*;
use std::{io::Read, os::unix::net::UnixStream};

fn deliver(command: &HostCommand, bytes: &[u8]) -> Result<Value> {
    let paths = ServicePaths::default();
    let [local, _] = peer::peers()?;
    let schema = serde_json::from_str(include_str!(
        "../../../../schemas/host/v1/host-response.json"
    ))?;
    let exchange = |body| -> Result<Value> {
        let reply = host::exchange(
            UnixStream::connect(&paths.ipc_socket)?,
            &local.source,
            command,
            body,
            false,
        )?;
        ensure!(jsonschema::is_valid(&schema, &reply), Error::BadSchema);
        Ok(reply)
    };
    // Never retry a possibly committed write without looking it up.
    let status = exchange(None)?;
    if status["status"] == "error" {
        return Ok(json!({"stage":"status","error":status["error"]}));
    }
    if status["data"]["state"] == "accepted" {
        return Ok(json!({"receipt":status["data"],"replay":true}));
    }
    ensure!(status["data"]["state"] == "absent", Error::BadSchema);
    let sent = exchange(Some(bytes));
    if let Ok(reply) = &sent
        && reply["status"] == "error"
        && reply["error"] != "UnknownCommit"
    {
        return Ok(json!({"stage":"ingest","error":reply["error"]}));
    }
    let confirmed = exchange(None)?;
    if confirmed["data"]["state"] != "accepted" {
        return Ok(
            json!({"stage":"status","error":confirmed["error"].as_str().unwrap_or("UnknownCommit")}),
        );
    }
    if let Ok(reply) = sent
        && reply["status"] == "ok"
    {
        ensure!(confirmed["data"] == reply["data"], Error::Conflict);
    }
    Ok(json!({"receipt":confirmed["data"],"replay":false}))
}

pub fn run(key: &str) -> Result<Value> {
    let mut bytes = Vec::new();
    std::io::stdin().take(MAX + 1).read_to_end(&mut bytes)?;
    let command = peer::direct_command(key, &bytes);
    command.validate()?;
    let header = deliver(&command, &bytes)?;
    if header.get("receipt").is_none() {
        return Ok(header);
    }
    println!("{header}");
    let mut after = Value::Null;
    let start = Instant::now();
    let paths = ServicePaths::default();
    loop {
        let raw = serde_json::to_vec(&json!({"v":1,"id":"batch","op":"host.read",
            "payload":{"receipt":header["receipt"],"query":{"page":{"limit":128,"after":after}}}}))?;
        let reply = host::read::exchange(UnixStream::connect(&paths.ipc_socket)?, &raw, false)?;
        if reply["status"] == "error" {
            return Ok(json!({"stage":"read","error":reply["error"]}));
        }
        let data = &reply["data"];
        match data["state"].as_str() {
            Some("pending")
                if after.is_null()
                    && start.elapsed()
                        < Duration::from_secs(if cfg!(feature = "ocr-trial") {
                            600
                        } else {
                            120
                        }) =>
            {
                std::thread::sleep(Duration::from_millis(200));
            }
            Some("pending") => return Ok(json!({"stage":"read","error":"pending"})),
            Some("failed") => return Ok(json!({"stage":"extract","error":data["reason"]})),
            Some("page") => {
                println!("{data}");
                after = data["next"].clone();
                if after.is_null() {
                    return Ok(Value::Null);
                }
            }
            _ => anyhow::bail!(Error::BadSchema),
        }
    }
}
