mod support;

use anyhow::Result;
use serde_json::Value;
use support::{Lab, command, packet};
use unidock_model::{Accepted, hash};
use unidock_pg::Cut;

#[tokio::test]
async fn uncertain_text_seals_without_blocks_or_guessed_content() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let payload = b"sentinel Pr\xfcfung der Gr\xf6\xdfe";
    let mut cmd = command(false);
    cmd.bytes = payload.len() as u64;
    cmd.sha = hash(payload);
    let response = lab
        .exchange(
            packet(&cmd, false),
            Some(payload.to_vec()),
            Cut::None,
            false,
        )
        .await?;
    assert_eq!(response["data"]["state"], "accepted");
    let accepted: Accepted = serde_json::from_value(response["data"].clone())?;
    let snap = unidock_cli::Runtime {
        db: &mut lab.db,
        files: &lab.files,
        worker: &lab.worker,
        policy: &lab.gate,
    }
    .build(&cmd, &accepted, false)
    .await?;
    let locators: Vec<Value> = sqlx::query_scalar(
        "SELECT locator FROM lib_part p JOIN lib_snapshot s USING(snap)
         WHERE snap = $1 AND s.state = 'sealed' AND p.state = 'gap'
         AND p.reason = 'encoding_uncertain' AND p.blocks = 0",
    )
    .bind(snap)
    .fetch_all(&mut lab.db)
    .await?;
    assert_eq!(locators.len(), 1);
    assert_eq!(locators[0]["encoding_check"]["verified"], false);
    assert!(!locators[0].to_string().contains("sentinel"));
    assert_eq!(lab.count("SELECT count(*) FROM lib_block").await?, 0);
    Ok(())
}
