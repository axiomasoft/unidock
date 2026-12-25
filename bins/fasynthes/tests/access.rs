mod support;
use anyhow::Result;
use fasynthes_core::check_scope;
use fasynthes_pg::Cut;
use support::*;
#[tokio::test]
async fn revoke_before_effect() -> Result<()> {
    for stage in 0..4 {
        let mut l = Lab::new(false).await?;
        let mut t = l.task(true).await?;
        if stage < 2 {
            let (kind, crop) = if stage == 0 {
                ("DerivedPixels", Some([0, 0, 120, 100]))
            } else {
                ("OriginalPinned", None)
            };
            assert!(check_scope(kind, crop, [0, 0, 100, 100], false, false).is_err());
            t.plan["inputs"][0]["crop_box"] = serde_json::json!(crop);
            t.plan["inputs"][0]["payload_kind"] = serde_json::json!(kind);
            assert!(t.reserve(&mut l.db, &l.gate, 60000).await.is_err());
            assert_eq!(l.count("SELECT count(*) FROM wrk_attempt").await?, 0);
        } else {
            t.reserve(&mut l.db, &l.gate, 60000).await?;
            if stage == 3 {
                t.arm(&mut l.db, &l.gate).await?;
            }
            l.revoke().await?;
            if stage == 2 {
                assert!(t.arm(&mut l.db, &l.gate).await.is_err());
                t.release(&mut l.db).await?;
                assert_eq!(l.balance().await?, 100);
            } else {
                assert!(
                    l.simulator()
                        .dispatch(&mut l.db, &l.gate, &t, false)
                        .await
                        .is_err()
                );
                assert!(t.release(&mut l.db).await.is_err());
            }
        }
        assert_eq!(l.counters().1, 0);
    }
    Ok(())
}
#[tokio::test]
async fn ancestor_after_send() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let direct = l.build(false, false).await?;
    let t = l.task(true).await?;
    t.reserve(&mut l.db, &l.gate, 60000).await?;
    t.arm(&mut l.db, &l.gate).await?;
    let sim = l.simulator();
    let answer = l
        .simulator()
        .dispatch(&mut l.db, &l.gate, &t, false)
        .await?
        .unwrap();
    l.revoke().await?;
    assert_eq!(
        t.received(&mut l.db, &l.gate, &answer, Some("mock"))
            .await?,
        "denied"
    );
    t.settle(&mut l.db, &sim.invoice(&t)?).await?;
    assert_eq!(l.balance().await?, 99);
    assert_eq!(
        l.count(
            "SELECT count(*) FROM wrk_attempt WHERE validation='denied' AND output_ref IS NULL"
        )
        .await?,
        1
    );
    assert_eq!(l.count("SELECT count(*) FROM wrk_candidate").await?, 0);
    assert!(l.cell(true, &t.base).await.is_err());
    assert!(l.cell(false, &t.base).await.is_err());
    assert_eq!(l.cell(false, &direct).await?["cache"]["lexeme"], "600");
    assert_eq!(
        l.deliver(&command(true), Cut::None, true).await?["error"],
        "Denied"
    );
    Ok(())
}
