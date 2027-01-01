//! Ranked traversal must agree with the first complete result set.
mod support;
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use support::{Lab, command, packet};
use unidock_cli::Runtime;
use unidock_model::{Accepted, hash};
use unidock_pg::{
    Cut,
    search::{Library, Lookup, stage},
};

async fn add(lab: &mut Lab, key: &str, text: &str) -> Result<()> {
    let mut c = command(false);
    c.delivery_key = key.to_owned();
    c.external.object_key = key.to_owned();
    let data = format!("{text}\n").into_bytes();
    c.bytes = data.len() as u64;
    c.sha = hash(&data);
    let response = lab
        .exchange(packet(&c, false), Some(data), Cut::None, false)
        .await?;
    ensure!(response["status"] == "ok");
    let r: Accepted = serde_json::from_value(response["data"].clone())?;
    Runtime {
        db: &mut lab.db,
        files: &lab.files,
        worker: &lab.worker,
        policy: &lab.gate,
    }
    .build(&c, &r, false)
    .await?;
    Ok(())
}

macro_rules! library {
    ($lab:ident) => {
        Library {
            permit: &$lab.gate.library()?,
            policy: &$lab.gate,
        }
    };
}

async fn check(mode: &str) -> Result<()> {
    let mut lab = Lab::new(false).await?;
    add(&mut lab, "earlier", "xneedle").await?;
    add(&mut lab, "later", "needle needle needle").await?;
    add(&mut lab, "last", "xneedle").await?;
    let staged = stage(&mut lab.db, &lab.gate).await?;
    library!(lab).publish(&mut lab.db, staged).await?;
    let mut q: Lookup =
        serde_json::from_value(json!({"mode":mode,"term":"needle","ranked":true,"limit":50}))?;
    let reference = library!(lab).lookup(&mut lab.db, &q, None).await?;
    assert_eq!(reference["found"], 3);
    assert_eq!(reference["hits"][0]["title"], "later");
    for limit in [1, 2] {
        q.limit = limit;
        let mut pages = Vec::new();
        let mut token: Option<String> = None;
        loop {
            let result = library!(lab)
                .lookup(&mut lab.db, &q, token.as_deref())
                .await?;
            assert_ne!(result["found"], 0);
            pages.extend(result["hits"].as_array().unwrap().iter().cloned());
            ensure!(pages.len() <= 3);
            token = result["cursor"].as_str().map(str::to_owned);
            assert_eq!(result["more"], token.is_some());
            if token.is_none() {
                break;
            }
        }
        assert_eq!(Value::Array(pages), reference["hits"]);
    }
    Ok(())
}

#[tokio::test]
async fn ranked_cursor_respects_score_and_breaks_ties_by_anchor() -> Result<()> {
    check("literal").await
}

#[tokio::test]
async fn hybrid_cursor_respects_fusion_order() -> Result<()> {
    check("hybrid").await
}
