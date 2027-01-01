mod support;

use anyhow::Result;
use serde_json::{Value, json};
use std::os::unix::net::UnixStream;
use support::Lab;
use unidock_core::hardening::Priority;
use unidock_io::host;
use unidock_model::{Error, hash};
use unidock_pg::{Cut, Ingress, connect};

const CONTRACT: &[u8] = include_bytes!("../../../schemas/host/v1/host-capabilities.json");

fn request() -> Value {
    json!({"v":1,"id":"caps","op":"host.capabilities","payload":{"schema":hash(CONTRACT)}})
}

async fn exchange(lab: &Lab, bytes: &[u8], allow: bool) -> Result<Value> {
    let mut db = Ingress {
        source: "lab".into(),
        cut: Cut::None,
        coordinator: connect(&lab.socket, &lab.fs, "coordinator").await?,
        ingress: connect(&lab.socket, &lab.fs, "ingress").await?,
    };
    let (a, mut b) = UnixStream::pair()?;
    host::control(&mut b, 1, &host::hello())?;
    host::send(&mut b, 1, bytes)?;
    host::serve_with_admission(
        a,
        host::credentials(&b)?.0,
        &mut db,
        &lab.gate,
        &lab.files,
        &lab.worker,
        |priority| {
            assert!(matches!(priority, Priority::P1));
            if allow { Ok(()) } else { Err(Error::Limit) }
        },
    )
    .await?;
    let ack: Value = serde_json::from_slice(&host::frame(&mut b, 4)?)?;
    assert_eq!(ack["data"], host::hello()["payload"]);
    let reply: Value = serde_json::from_slice(&host::frame(&mut b, 4)?)?;
    assert_eq!(reply["epoch"], ack["epoch"]);
    Ok(reply)
}

#[tokio::test]
async fn capabilities_match_the_live_registry_without_a_document() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let schema = serde_json::from_slice(CONTRACT)?;
    assert!(jsonschema::is_valid(&schema, &request()));
    let response = exchange(&lab, &serde_json::to_vec(&request())?, true).await?;
    assert_eq!(response["status"], "ok", "{response}");
    assert_eq!(response["id"], "caps");
    assert!(jsonschema::is_valid(&schema, &response));
    let manifest = lab.worker.ready()?;
    let data = &response["data"];
    assert_eq!(data["formats"], manifest["formats"]);
    assert_eq!(data["formats"], json!(unidock_reader_api::ALL));
    assert_eq!(data["reader_sha"], manifest["binary_sha"]);
    assert_eq!(data["limits"], manifest["limits"]);
    let pdf = if unidock_reader_api::ALL.contains(&"pdf") {
        "structure_only"
    } else {
        "disabled"
    };
    assert_eq!(data["pdf"], pdf);
    assert_eq!(lab.count("SELECT count(*) FROM lib_acquisition").await?, 0);
    assert_eq!(lab.counters(), (0, 0));
    Ok(())
}

#[tokio::test]
async fn capabilities_reject_duplicates_unpinned_contracts_and_overload() -> Result<()> {
    let lab = Lab::new(false).await?;
    let mut bad = request();
    bad["payload"]["schema"] = json!("0".repeat(64));
    let mut extra = request();
    extra["payload"]["document"] = json!(1);
    let duplicate = request().to_string().replace("\"v\":1", "\"v\":0,\"v\":1");
    assert_ne!(duplicate, request().to_string());
    for bytes in [
        serde_json::to_vec(&bad)?,
        serde_json::to_vec(&extra)?,
        duplicate.into_bytes(),
    ] {
        let response = exchange(&lab, &bytes, true).await?;
        assert_eq!(response["error"], "BadSchema");
        assert!(response["data"].is_null());
    }
    let response = exchange(&lab, &serde_json::to_vec(&request())?, false).await?;
    assert_eq!(response["error"], "Limit");
    assert!(response["data"].is_null());
    Ok(())
}

#[tokio::test]
async fn python_bridge_discovers_the_installed_reader() -> Result<()> {
    use std::{os::unix::net::UnixListener, path::Path, process::Command, time::Duration};

    let lab = Lab::new(false).await?;
    let mut db = Ingress {
        source: "lab".into(),
        cut: Cut::None,
        coordinator: connect(&lab.socket, &lab.fs, "coordinator").await?,
        ingress: connect(&lab.socket, &lab.fs, "ingress").await?,
    };
    let path = lab.tmp.path().join("ipc").join("caps.sock");
    let listener = UnixListener::bind(&path)?;
    listener.set_nonblocking(true)?;
    let py = std::thread::spawn(move || {
        Command::new("python3")
            .current_dir(Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."))
            .args(["-B", "-m", "adapters.host.sdk.bridge", "--socket"])
            .arg(path)
            .args(["--source", "lab", "--timeout-s", "10", "capabilities"])
            .output()
    });
    let deadline = std::time::Instant::now() + Duration::from_secs(15);
    let stream = loop {
        match listener.accept() {
            Ok((s, _)) => break s,
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                anyhow::ensure!(
                    !py.is_finished() && std::time::Instant::now() < deadline,
                    "bridge did not connect"
                );
                std::thread::sleep(Duration::from_millis(10));
            }
            Err(e) => return Err(e.into()),
        }
    };
    let uid = host::credentials(&stream)?.0;
    host::serve(stream, uid, &mut db, &lab.gate, &lab.files, &lab.worker).await?;
    let output = py.join().unwrap()?;
    assert!(output.status.success());
    let reply: Value = serde_json::from_slice(&output.stdout)?;
    assert_eq!(reply["status"], "ok");
    assert_eq!(reply["data"]["formats"], lab.worker.ready()?["formats"]);
    Ok(())
}
