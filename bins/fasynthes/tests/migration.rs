//! New writes on the promoted, disposable archive recovery node only.
mod support;
use anyhow::{Result, ensure};
use fasynthes_pg::{
    connect,
    delivery::{apply, events},
};
use support::*;

#[tokio::test]
#[ignore = "tests/verify-migration.sh supplies a recovered node"]
async fn post_cut() -> Result<()> {
    ensure!(std::env::var_os("FS_PITR_CID").is_some());
    let mut l = Lab::new(true).await?;
    let direct = l.build(false, false).await?;
    let mut second = command(false);
    second.external.version_key = "100".into();
    second.delivery_key = "new-edition".into();
    second.version_no = 2;
    for _ in 0..2 {
        assert_eq!(
            l.deliver(&second, fasynthes_pg::Cut::None, false).await?["status"],
            "ok"
        );
    }
    let t = l.task(true).await?;
    t.reserve(&mut l.db, &l.gate, 60000).await?;
    t.arm(&mut l.db, &l.gate).await?;
    let sim = l.simulator();
    let answer = sim.dispatch(&mut l.db, &l.gate, &t, false).await?.unwrap();
    t.received(&mut l.db, &l.gate, &answer, Some("mock"))
        .await?;
    for _ in 0..2 {
        t.settle(&mut l.db, &sim.invoice(&t)?).await?;
    }
    assert_eq!(l.balance().await?, 99);
    assert_eq!(l.counters().1, 1);
    let mut sink = connect(&l.socket, &l.sink, "consumer").await?;
    for who in ["X", "Y"] {
        for eid in events(&mut l.db, who, false).await? {
            apply(&mut l.db, &mut sink, who, &eid, &l.gate, false).await?;
        }
    }
    let start = std::time::Instant::now();
    l.revoke().await?;
    let revoked_us = start.elapsed().as_micros();
    assert_eq!(l.cell(false, &direct).await?["cache"]["lexeme"], "600");
    assert_eq!(l.count("SELECT count(*) FROM lib_revision").await?, 3);
    let root = std::path::PathBuf::from(std::env::var("FS_PITR_DIR")?);
    std::fs::write(
        root.join("delta.json"),
        serde_json::to_vec(&serde_json::json!({"address":direct,"revoked_us":revoked_us}))?,
    )?;
    for name in ["host", "policy", "originals", "steps", "executor"] {
        let copy = root.join(name);
        std::fs::create_dir(&copy)?;
        for f in std::fs::read_dir(l.tmp.path().join(name))? {
            let f = f?;
            std::fs::copy(f.path(), copy.join(f.file_name()))?;
        }
    }
    Ok(())
}
