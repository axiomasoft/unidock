use super::*;
use fasynthes_model::Error;
pub mod analysis;
pub mod billing;
pub fn profile() -> Value {
    json!({"family":"literal","targets":["E3","F3"],"context":["D3"],"mode":"DerivedGrid","training":false})
}
pub fn channel() -> Value {
    json!({"family":"simulator","model":"mock","unit":"USD-8","network":false})
}
pub async fn setup(
    db: &mut PgConnection,
    manifest: Value,
    barrier: (i64, String),
) -> Result<String> {
    ensure!(barrier == (1, "w1".into()), Error::Denied);
    let mut tx = db.begin().await?;
    let keep = json!({"policy":"keep","minimum_recovery":"recheck_layer"});
    let reader = if manifest["trial"] == true {
        "pdf"
    } else {
        "office"
    };
    let space = crate::policy::bootstrap::seed(
        &mut tx,
        keep,
        &[
            (reader, "reader", manifest),
            ("literal", "profile", profile()),
            ("simulator", "executor", channel()),
        ],
    )
    .await?;
    sqlx::raw_sql("UPDATE lib_handler SET status='enabled' WHERE status='staged';
 INSERT INTO lib_resource_pool VALUES('lab',16777216,0);
 INSERT INTO wrk_wallet VALUES('wallet','USD-8',100,100);
 UPDATE lib_gate SET ready=true;
 SELECT subscribe(1,c,2,ARRAY['revision.revoked','quality.changed','head.promoted','run.updated']) FROM (VALUES('X'),('Y')) t(c)").execute(&mut *tx).await?;
    tx.commit().await?;
    Ok(space)
}
pub fn validate_answer(
    task: &Value,
    grid: &Value,
    answer: &Value,
    model: Option<&str>,
) -> Result<()> {
    ensure!(
        model == Some("mock")
            && task["targets"] == json!(["E3", "F3"])
            && task["context"] == json!(["D3"])
            && answer["job"] == task["job"]
            && answer["v"] == 1
            && answer["gaps"] == json!([]),
        "invalid"
    );
    ensure!(answer.as_object().is_some_and(|o| o.len() == 4), "invalid");
    let mut seen = std::collections::HashSet::new();
    for v in answer["items"]
        .as_array()
        .ok_or_else(|| anyhow::anyhow!("invalid"))?
    {
        let item = v["item"].as_str().unwrap_or_default();
        ensure!(
            v.as_object().is_some_and(|o| o.len() == 2)
                && matches!(item, "E3" | "F3")
                && seen.insert(item)
                && v["lexeme"].is_string()
                && grid[item]["cache"]["state"] == "present"
                && v["lexeme"] == grid[item]["cache"]["lexeme"],
            "invalid"
        );
    }
    ensure!(seen.len() == 2, "invalid");
    Ok(())
}
