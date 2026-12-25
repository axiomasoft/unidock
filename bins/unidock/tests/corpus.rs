mod support;
use anyhow::Result;
use serde_json::json;
use support::*;
use unidock_core::PolicyGate;
use unidock_model::hash;
use unidock_pg::{analysis, connect, delivery, resolve};
#[tokio::test]
async fn corpus() -> Result<()> {
    let mut l = Lab::new(true).await?;
    for slot in [false, true] {
        let c = command(slot);
        let a = l.accept(slot).await?;
        assert_eq!(
            a.doc,
            resolve(&mut l.db, &c, &a.rev, &l.gate.require(&c, "read")?).await?
        );
        assert_eq!(a, l.accept(slot).await?);
    }
    for (sql, n) in [
        ("SELECT count(*) FROM lib_document", 2),
        (
            "SELECT count(*) FROM lib_revision WHERE parent IS NULL AND entry_no IS NULL",
            2,
        ),
        (
            "SELECT count(*) FROM lib_acquisition WHERE retain_to='infinity'",
            2,
        ),
        ("SELECT count(*) FROM host_refs", 2),
        ("SELECT count(*) FROM lib_allocation", 2),
        ("SELECT count(*) FROM lib_replica", 2),
        ("SELECT count(*) FROM lib_blob WHERE bytes=7051", 1),
        (
            "SELECT count(*) FROM wrk_event WHERE kind='revision.added'",
            2,
        ),
    ] {
        assert_eq!(l.count(sql).await?, n);
    }
    let mut paths = Vec::new();
    for slot in [false, true] {
        let mut a = l.build(slot, false).await?;
        let before = l.counters();
        l.reconnect().await?;
        for (key, v) in [("D3", "5"), ("E3", "120"), ("F3", "600")] {
            a.selector.cell = key.into();
            let cell = l.cell(slot, &a).await?;
            assert_eq!(cell["cache"]["lexeme"], v);
            if key == "F3" {
                assert_eq!(cell["formula"]["source"], "D3*E3");
            }
        }
        let c = command(slot);
        let result =
            unidock_pg::blocks::search(&mut l.db, &l.gate.require(&c, "search")?, &c, &a, "600")
                .await?;
        let mut other = a.clone();
        other.part = "sheet2".into();
        other.anchor = "sheet2-row3".into();
        let mut last = other.clone();
        last.anchor = "sheet2-row7".into();
        last.selector.cell = "F7".into();
        assert_eq!(result["hits"], json!([a, other, last]));
        other.anchor = "row3".into();
        assert!(l.cell(slot, &other).await.is_err());
        assert_eq!(result["gaps"].as_array().unwrap().len(), 0);
        assert_eq!(l.counters(), before);
        paths.push(a);
    }
    assert_eq!(l.count("SELECT count(*) FROM lib_snapshot WHERE state='sealed' AND inventory='complete' AND expected=3").await?,2);
    assert_eq!(
        l.count("SELECT count(*) FROM lib_part WHERE reason='fixture_subset'")
            .await?,
        0
    );
    assert_eq!(l.count("SELECT count(*) FROM lib_block").await?, 26);
    std::fs::rename(&l.files.root, l.tmp.path().join("sealed"))?;
    let before = l.counters();
    let direct = analysis::plan(
        &mut l.db,
        command(false),
        paths[0].clone(),
        "question",
        &l.gate,
    )
    .await?;
    direct
        .publish(
            &mut l.db,
            &l.gate.require(&command(false), "publish")?,
            &direct.literal(),
            false,
        )
        .await?;
    assert_eq!(
        direct.run,
        analysis::open(
            &mut l.db,
            &command(false),
            &paths[0],
            "alias",
            &l.gate.require(&command(false), "read")?
        )
        .await?
    );
    let t = analysis::plan(
        &mut l.db,
        command(true),
        paths[1].clone(),
        "simulation",
        &l.gate,
    )
    .await?;
    t.reserve(&mut l.db, &l.gate, 60000).await?;
    t.arm(&mut l.db, &l.gate).await?;
    let sim = l.simulator();
    let answer = sim.dispatch(&mut l.db, &l.gate, &t, false).await?.unwrap();
    assert_eq!(
        t.received(&mut l.db, &l.gate, &answer, Some("mock"))
            .await?,
        "accepted"
    );
    t.settle(&mut l.db, &sim.invoice(&t)?).await?;
    assert_eq!(l.balance().await?, 99);
    assert_eq!(l.counters(), (before.0, 1));
    let mut sink = connect(&l.socket, &l.sink, "consumer").await?;
    let mut events = vec![];
    for who in ["X", "Y"] {
        for event in delivery::events(&mut l.db, who, false).await? {
            assert_eq!(
                delivery::apply(&mut l.db, &mut sink, who, &event, &l.gate, false).await?,
                "applied"
            );
        }
        let count: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM sink.effect WHERE consumer=$1 AND result_ref=$2",
        )
        .bind(who)
        .bind(&paths[0].snap)
        .fetch_one(&mut sink)
        .await?;
        assert_eq!(count, 1);
        assert!(delivery::events(&mut l.db, who, false).await?.is_empty());
        events.push(sqlx::query_scalar::<_,String>("SELECT string_agg(h.occurrence||'/'||e.kind,',' ORDER BY h.occurrence,e.kind) FROM wrk_delivery d JOIN wrk_event e USING(eid) JOIN host_refs h USING(rev) WHERE d.consumer=$1 AND d.ack IS NOT NULL").bind(who).fetch_one(&mut l.db).await?);
    }
    assert_eq!(events[0], events[1]);
    assert_eq!(
        l.count("SELECT count(*) FROM wrk_delivery WHERE ack IS NOT NULL")
            .await?,
        8
    );
    let blocks:Vec<String>=sqlx::query_scalar("SELECT h.occurrence||'/'||a.ref||'/'||encode(b.raw_sha,'hex') FROM lib_block b JOIN lib_anchor a USING(snap,part,n) JOIN lib_snapshot s USING(snap) JOIN host_refs h USING(rev) ORDER BY h.occurrence,b.part,b.n").fetch_all(&mut l.db).await?;
    let raw_rows = sqlx::query(
        "SELECT codec, body, raw_size, raw_sha::bytea, packed_sha::bytea FROM lib_block",
    )
    .fetch_all(&mut l.db)
    .await?;
    let mut merge_hits = 0usize;
    for r in raw_rows {
        use sqlx::Row;
        let dec = unidock_pg::blocks::decode_block(
            r.try_get::<&str, _>(0)?,
            r.try_get::<&[u8], _>(1)?,
            r.try_get::<i32, _>(2)?,
            r.try_get::<&[u8], _>(3)?,
            r.try_get::<&[u8], _>(4)?,
        )?;
        let val: serde_json::Value = serde_json::from_slice(&dec)?;
        if val["merges"] == json!(["A1:F1"]) {
            merge_hits += 1;
        }
    }
    assert_eq!(merge_hits, 4);
    let sets = hash(json!([blocks, events]).to_string());
    assert_eq!(
        sets,
        "fea6e0521f743f10295bef5fa84dd59e0626d4b6af14f54bab8b6425a20bf3c9"
    );
    println!(
        "P04 bytes=7051 docs=2 rev=2 blobs=1 blocks=26 gaps=0 reads={} calls=1 wallet=99 ack=8 direct_head_ack=2 sets={sets}",
        before.0
    );
    Ok(())
}
