mod support;

use anyhow::Result;
use fasynthes_model::ExtensibleObservation;
use serde_json::json;
use sqlx::{query, query_scalar};
use support::*;

#[tokio::test]
async fn unlogged_staging_partitioned_search_stage_and_not_valid_constraint() -> Result<()> {
    let mut lab = Lab::new(false).await?;

    // 1. UNLOGGED ocr_staging + TRUNCATE.
    query(
        "INSERT INTO wrk_ocr_staging(snap,part,page_no,seq,payload)
         VALUES('s1','ocr1',1,0,$1)",
    )
    .bind(json!({"text": "draft", "confidence": 0.88}))
    .execute(&mut lab.db)
    .await?;
    let cnt: i64 = query_scalar("SELECT count(*) FROM wrk_ocr_staging")
        .fetch_one(&mut lab.db)
        .await?;
    assert_eq!(cnt, 1);
    query("TRUNCATE wrk_ocr_staging")
        .execute(&mut lab.db)
        .await?;
    let cnt_after: i64 = query_scalar("SELECT count(*) FROM wrk_ocr_staging")
        .fetch_one(&mut lab.db)
        .await?;
    assert_eq!(cnt_after, 0);

    // 2. List-partitioned search_entry_stage attach / load / drop partition.
    let part_name: String = query_scalar("SELECT attach_search_stage(42)")
        .fetch_one(&mut lab.db)
        .await?;
    assert_eq!(part_name, "srch_entry_stage_g42");
    query(
        "INSERT INTO srch_entry_stage(gen,snap,ref,fragment,body,mapping)
         VALUES(42,'s1','row1',0,'тест партиции','{}'::jsonb)",
    )
    .execute(&mut lab.db)
    .await?;
    let staged_cnt: i64 = query_scalar("SELECT count(*) FROM srch_entry_stage WHERE gen=42")
        .fetch_one(&mut lab.db)
        .await?;
    assert_eq!(staged_cnt, 1);
    query("SELECT drop_search_stage(42)")
        .execute(&mut lab.db)
        .await?;
    let exists: bool = query_scalar("SELECT to_regclass('fs.srch_entry_stage_g42') IS NOT NULL")
        .fetch_one(&mut lab.db)
        .await?;
    assert!(!exists);

    // 3. NOT VALID -> VALIDATE CONSTRAINT is registered and validated on observation_number.
    let validated: bool = query_scalar(
        "SELECT convalidated FROM pg_constraint
         WHERE conname='obs_num_lexeme_len' AND conrelid='fs.srch_observation_number'::regclass",
    )
    .fetch_one(&mut lab.db)
    .await?;
    assert!(validated);

    // 4. Forward-compatible #[serde(flatten)] round-trip preserves unknown keys.
    let raw = json!({
        "v": 2,
        "layer": "ocr",
        "state": "present",
        "text": "600,00",
        "future_field": {"nested": true}
    });
    let obs: ExtensibleObservation = serde_json::from_value(raw.clone())?;
    assert_eq!(serde_json::to_value(obs)?, raw);
    Ok(())
}
