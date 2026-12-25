mod support;
use anyhow::Result;
use fasynthes_core::PolicyGate;
use fasynthes_pg::analysis::open;
use serde_json::json;
use support::*;

#[tokio::test]
async fn local_and_simulated() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let local = l.task(false).await?;
    let c = command(false);
    local
        .publish(
            &mut l.db,
            &l.gate.require(&c, "publish")?,
            &local.literal(),
            false,
        )
        .await?;
    assert_eq!(
        local.run,
        open(
            &mut l.db,
            &c,
            &local.base,
            "another",
            &l.gate.require(&c, "read")?
        )
        .await?
    );
    assert_eq!(l.count("SELECT count(*) FROM wrk_evidence JOIN wrk_input USING(job,item) WHERE role='target' AND item IN ('E3','F3')").await?,2);
    let t = l.task(true).await?;
    t.reserve(&mut l.db, &l.gate, 60000).await?;
    assert_eq!(l.balance().await?, 90);
    t.arm(&mut l.db, &l.gate).await?;
    let sim = l.simulator();
    let answer = sim.dispatch(&mut l.db, &l.gate, &t, false).await?.unwrap();
    assert!(sim.inspect(&t)?);
    assert_eq!(
        t.received(&mut l.db, &l.gate, &answer, Some("mock"))
            .await?,
        "accepted"
    );
    t.settle(&mut l.db, &sim.invoice(&t)?).await?;
    assert_eq!(l.balance().await?, 99);
    assert_eq!(
        l.count("SELECT count(*) FROM wrk_run WHERE state='complete'")
            .await?,
        2
    );
    assert_eq!(l.count("SELECT count(*) FROM wrk_evidence").await?, 4);
    assert_eq!(l.counters().1, 1);
    println!("P04 runs=2 targets=4 evidence=4 calls=1 wallet=99");
    Ok(())
}
#[tokio::test]
async fn unknown_and_late_bill() -> Result<()> {
    for before in [true, false] {
        let mut l = Lab::new(false).await?;
        let t = l.task(true).await?;
        t.reserve(&mut l.db, &l.gate, 200).await?;
        t.arm(&mut l.db, &l.gate).await?;
        let sim = l.simulator();
        drop(sim.dispatch(&mut l.db, &l.gate, &t, before).await?);
        let inspection = l.binary().arg("inspect").output()?;
        assert!(inspection.status.success());
        assert_eq!(
            serde_json::from_slice::<(usize, usize)>(&inspection.stdout)?,
            (1, usize::from(!before))
        );
        l.reconnect().await?;
        assert_eq!(l.simulator().inspect(&t)?, !before);
        assert!(t.call_step(&mut l.db, &l.gate).await.is_err());
        assert!(t.release(&mut l.db).await.is_err());
        assert_eq!(l.counters().1, usize::from(!before));
        sqlx::query("SELECT pg_sleep(0.21)")
            .execute(&mut l.db)
            .await?;
        t.expire(&mut l.db).await?;
        assert_eq!(l.count("SELECT count(*) FROM wrk_attempt JOIN wrk_job USING(job) WHERE funding='frozen' AND state='failed'").await?,1);
        assert_eq!(l.balance().await?, 90);
        if !before {
            t.settle(&mut l.db, &sim.invoice(&t)?).await?;
            t.settle(&mut l.db, &sim.invoice(&t)?).await?;
            assert_eq!(l.balance().await?, 99);
            assert_eq!(
                l.count("SELECT count(*) FROM wrk_ledger WHERE kind='settle'")
                    .await?,
                1
            );
        }
    }
    Ok(())
}
#[tokio::test]
async fn invalid_answer() -> Result<()> {
    for case in 0..4 {
        let mut l = Lab::new(false).await?;
        let t = l.task(true).await?;
        t.reserve(&mut l.db, &l.gate, 60000).await?;
        t.arm(&mut l.db, &l.gate).await?;
        let sim = l.simulator();
        let mut answer = l
            .simulator()
            .dispatch(&mut l.db, &l.gate, &t, false)
            .await?
            .unwrap();
        let mut model = Some("mock");
        match case {
            0 => {
                answer["items"].as_array_mut().unwrap().pop();
            }
            1 => answer["items"][0] = json!({"item":"D3","lexeme":"5"}),
            2 => answer["items"][1]["lexeme"] = json!("601"),
            _ => model = None,
        }
        assert_eq!(
            t.received(&mut l.db, &l.gate, &answer, model).await?,
            "invalid"
        );
        assert_eq!(l.count("SELECT count(*) FROM wrk_candidate").await?, 0);
        t.settle(&mut l.db, &sim.invoice(&t)?).await?;
        assert_eq!(l.balance().await?, 99);
    }
    Ok(())
}

#[tokio::test]
async fn separate_grants_cancel_refund() -> Result<()> {
    for cancel in [false, true] {
        let mut l = Lab::new(false).await?;
        let t = l.task(true).await?;
        t.reserve(&mut l.db, &l.gate, 60000).await?;
        let missing = sqlx::query("SELECT arm(1,$1,'worker',$2,$3,NULL)")
            .bind(&t.job)
            .bind(t.lease.fence)
            .bind(t.attempt())
            .execute(&mut l.db)
            .await
            .unwrap_err();
        assert!(missing.to_string().contains("host grant"));
        t.arm(&mut l.db, &l.gate).await?;
        for op in ["upload.armed", "call.armed"] {
            let missing = sqlx::query("SELECT step_record(1,$1,sha256('fake'),$2,'{}',NULL)")
                .bind(t.attempt())
                .bind(op)
                .execute(&mut l.db)
                .await
                .unwrap_err();
            assert!(missing.to_string().contains("host grant"));
        }
        let sim = l.simulator();
        sim.dispatch(&mut l.db, &l.gate, &t, false).await?;
        if cancel {
            sqlx::query("SELECT cancel_run(1,$1,'owner',sha256('stop'))")
                .bind(&t.run)
                .execute(&mut l.db)
                .await?;
            assert_eq!(
                l.count("SELECT count(*) FROM wrk_attempt WHERE funding='frozen'")
                    .await?,
                1
            );
            assert!(t.call_step(&mut l.db, &l.gate).await.is_err());
        } else {
            t.received(&mut l.db, &l.gate, &t.literal(), Some("mock"))
                .await?;
        }
        t.settle(&mut l.db, &sim.invoice(&t)?).await?;
        for _ in 0..2 {
            sqlx::query("SELECT adjust(1,$1,1,sha256('refund'))")
                .bind(t.attempt())
                .execute(&mut l.db)
                .await?;
        }
        assert_eq!(l.balance().await?, 100);
        assert!(
            sqlx::query("SELECT adjust(1,$1,1,sha256('again'))")
                .bind(t.attempt())
                .execute(&mut l.db)
                .await
                .is_err()
        );
    }
    Ok(())
}
