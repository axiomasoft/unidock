mod support;

use anyhow::Result;
use serde_json::{Value, json};
use std::os::unix::net::UnixStream;
use support::*;
use unidock_core::PolicyGate;
use unidock_io::host;
use unidock_model::{Accepted, hash};
use unidock_pg::{Cut, Ingress, blocks, connect};

const SUMMARY: &[u8] = include_bytes!("../../../schemas/host/v1/content-summary.json");

async fn read(lab: &Lab, receipt: &Accepted, query: Value, summary: bool) -> Result<Value> {
    let mut db = Ingress {
        source: "lab".into(),
        cut: Cut::None,
        coordinator: connect(&lab.socket, &lab.fs, "coordinator").await?,
        ingress: connect(&lab.socket, &lab.fs, "ingress").await?,
    };
    let mut r = json!(receipt);
    r["state"] = json!("accepted");
    let request = json!({"v":1,"id":"read","op":"host.read","payload":{"receipt":r,"query":query}});
    let mut hello = host::read::hello();
    if summary {
        hello["payload"]["content_summary"] = json!(hash(SUMMARY));
    }
    let (a, mut b) = UnixStream::pair()?;
    host::control(&mut b, 1, &hello)?;
    host::control(&mut b, 1, &request)?;
    host::serve(
        a,
        unsafe { libc::getuid() },
        &mut db,
        &lab.gate,
        &lab.files,
        &lab.worker,
    )
    .await?;
    let ack: Value = serde_json::from_slice(&host::frame(&mut b, 4)?)?;
    assert_eq!(ack["data"], hello["payload"]);
    let reply: Value = serde_json::from_slice(&host::frame(&mut b, 4)?)?;
    let mut base = reply.clone();
    if summary && matches!(reply["data"]["state"].as_str(), Some("page" | "item")) {
        let content = base["data"]
            .as_object_mut()
            .unwrap()
            .remove("content_summary")
            .unwrap();
        assert!(jsonschema::is_valid(
            &serde_json::from_slice(SUMMARY)?,
            &content
        ));
    }
    let schema = serde_json::from_str(include_str!("../../../schemas/host/v1/host-read.json"))?;
    assert!(jsonschema::is_valid(&schema, &base));
    Ok(reply)
}

async fn snapshot(lab: &mut Lab, states: &[&str], partial: bool) -> Result<Accepted> {
    let input = b"synthetic\n".to_vec();
    let c = synthetic_command(&input);
    let response = lab
        .exchange(packet(&c, false), Some(input), Cut::None, false)
        .await?;
    let receipt: Accepted = serde_json::from_value(response["data"].clone())?;
    let permit = lab.gate.require(&c, "build")?;
    let epoch = permit.epoch;
    let (snap, _) = blocks::start(&mut lab.db, &c, &receipt, &permit, &lab.worker.ready()?).await?;
    let locs: Vec<_> = (0..states.len())
        .map(|i| json!({"part":format!("p{i}"),"kind":"text"}))
        .collect();
    blocks::plan(&mut lab.db, &snap, &locs, epoch).await?;
    for (i, state) in states.iter().enumerate() {
        let lease = blocks::claim(&mut lab.db, epoch, &format!("{snap}-p{i}")).await?;
        let mut proofs = Vec::new();
        if matches!(*state, "stored" | "partial_gap") {
            let row = json!({"row":1,"text":"fixture"});
            proofs.push(
                blocks::put(
                    &mut lab.db,
                    &lease,
                    0,
                    &row,
                    &blocks::bounds(&row),
                    Cut::None,
                )
                .await?,
            );
        }
        let gap = matches!(*state, "gap" | "partial_gap").then_some("invalid_sheet");
        blocks::finish(&mut lab.db, &lease, &proofs, &locs[i], gap).await?;
    }
    let end = json!({"count":states.len(),"inventory":"fixture"});
    blocks::seal(&mut lab.db, &snap, &receipt.rev, epoch, &end, partial).await?;
    Ok(receipt)
}

#[tokio::test]
async fn complete_inventory_can_hide_a_later_gap() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let receipt = snapshot(&mut lab, &["stored", "empty", "gap"], false).await?;
    let start = json!({"page":{"limit":1}});
    let legacy = read(&lab, &receipt, start.clone(), false).await?;
    assert_eq!(legacy["data"]["inventory"], "complete");
    let first = read(&lab, &receipt, start, true).await?;
    let expected =
        json!({"state":"partial","readable_parts":2,"gap_parts":1,"partial_gap_parts":0});
    assert_eq!(first["data"]["content_summary"], expected);
    let point = json!({"address":first["data"]["items"][0]["address"]});
    assert_eq!(
        read(&lab, &receipt, point, true).await?["data"]["content_summary"],
        expected
    );
    let next = json!({"page":{"limit":1,"after":first["data"]["next"]}});
    assert_eq!(
        read(&lab, &receipt, next, true).await?["data"]["content_summary"],
        expected
    );
    let mut invalid = first["data"]["next"].clone();
    invalid["checksum"] = json!("0".repeat(64));
    let denied = read(
        &lab,
        &receipt,
        json!({"page":{"limit":1,"after":invalid}}),
        true,
    )
    .await?;
    assert_eq!(denied["error"], "Denied");
    assert_eq!(denied["data"], Value::Null);
    Ok(())
}

#[tokio::test]
async fn distinguish_complete_unreadable_and_partial_content() -> Result<()> {
    for (part, partial, state, readable, gaps, with_blocks) in [
        ("empty", false, "complete", 1, 0, 0),
        ("gap", false, "unreadable", 0, 1, 0),
        ("partial_gap", false, "partial", 0, 1, 1),
        ("stored", true, "partial", 1, 0, 0),
    ] {
        let mut lab = Lab::new(false).await?;
        let receipt = snapshot(&mut lab, &[part], partial).await?;
        let reply = read(&lab, &receipt, json!({"page":{"limit":1}}), true).await?;
        assert_eq!(
            reply["data"]["content_summary"],
            json!({
                "state":state,"readable_parts":readable,"gap_parts":gaps,"partial_gap_parts":with_blocks
            })
        );
    }
    Ok(())
}
