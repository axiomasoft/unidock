mod support;
use anyhow::Result;
use fasynthes_pg::{connect, delivery::*};
use sqlx::query_scalar;
use support::*;
#[tokio::test]
async fn lost_ack_and_restore() -> Result<()> {
    let mut l = Lab::new(false).await?;
    l.build(false, false).await?;
    let mut sink = connect(&l.socket, &l.sink, "consumer").await?;
    let event = events(&mut l.db, "X", false).await?.pop().unwrap();
    for (who, lost) in [("X", true), ("Y", false), ("X", false)] {
        assert_eq!(
            apply(&mut l.db, &mut sink, who, &event, &l.gate, lost).await?,
            "applied"
        );
        if who == "Y" {
            assert!(events(&mut l.db, "Y", false).await?.is_empty());
            assert_eq!(events(&mut l.db, "X", false).await?.len(), 1);
        }
    }
    assert_eq!(
        l.count("SELECT count(*) FROM wrk_delivery WHERE ack IS NOT NULL")
            .await?,
        2
    );
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM sink.effect")
            .fetch_one(&mut sink)
            .await?,
        2
    );
    // A fresh recipient represents loss of the inbox. Preserve both original ACKs.
    let fresh = Lab::new(false).await?;
    let mut restored = connect(&fresh.socket, &fresh.sink, "consumer").await?;
    for who in ["X", "Y"] {
        assert!(events(&mut l.db, who, false).await?.is_empty());
        assert_eq!(
            events(&mut l.db, who, true).await?,
            std::slice::from_ref(&event)
        );
        apply(&mut l.db, &mut restored, who, &event, &l.gate, false).await?;
    }
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM sink.latest_effect")
            .fetch_one(&mut restored)
            .await?,
        2
    );
    Ok(())
}
#[tokio::test]
async fn out_of_order() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let a = l.build(false, false).await?;
    let old = events(&mut l.db, "X", false).await?.pop().unwrap();
    let mut sink = connect(&l.socket, &l.sink, "consumer").await?;
    // Separate synthetic generation of the same head, with an explicit gap.
    let mut tx = sqlx::Connection::begin(&mut l.db).await?;
    sqlx::query("INSERT INTO lib_snapshot(snap,rev,reader,build_key,state,inventory) SELECT 'next',rev,reader,sha256('next'),'building','unknown' FROM lib_snapshot WHERE snap=$1").bind(&a.snap).execute(&mut *tx).await?;
    sqlx::raw_sql("INSERT INTO lib_part(snap,part,ordinal,locator,acl,state,reason,blocks,proof) VALUES('next','other',0,'{}','acl','gap','synthetic',0,sha256('gap'));
 SELECT seal(1,'next',sha256('next'),sha256('inv'),1)").execute(&mut *tx).await?;
    sqlx::query("SELECT promote(1,$1,'next',$2)")
        .bind(&a.rev)
        .bind(&a.snap)
        .execute(&mut *tx)
        .await?;
    tx.commit().await?;
    let new = events(&mut l.db, "X", false)
        .await?
        .into_iter()
        .find(|e| *e != old)
        .unwrap();
    for who in ["X", "Y"] {
        assert_eq!(
            apply(&mut l.db, &mut sink, who, &new, &l.gate, false).await?,
            "applied"
        );
        assert_eq!(
            apply(&mut l.db, &mut sink, who, &old, &l.gate, false).await?,
            "stale"
        );
    }
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM sink.latest_effect WHERE result_ref='next'")
            .fetch_one(&mut sink)
            .await?,
        2
    );
    Ok(())
}

#[tokio::test]
async fn late_subscription_and_revocation() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let remote = std::env::var_os("FS_SINK_SOCKET").map(std::path::PathBuf::from);
    let fallback = l.socket.clone();
    let path = remote.as_ref().unwrap_or(&fallback);
    if remote.is_some() {
        let mut ids = vec![];
        for p in [&l.socket, path] {
            let mut admin = connect(p, "postgres", "postgres").await?;
            ids.push(
                query_scalar::<_, String>(
                    "SELECT system_identifier::text FROM pg_control_system()",
                )
                .fetch_one(&mut admin)
                .await?,
            );
        }
        assert_ne!(ids[0], ids[1]);
        println!("E03 independent PG19 primaries");
    }
    let mut sink = connect(path, "recipient", "consumer").await?;
    let a = l.build(true, false).await?;
    let first = events(&mut l.db, "X", false).await?.remove(0);
    // Inject a recipient outage without affecting any other PG session.
    let mut broken = connect(path, "recipient", "consumer").await?;
    sqlx::query("SET default_transaction_read_only=on")
        .execute(&mut broken)
        .await?;
    assert!(
        apply(&mut l.db, &mut broken, "X", &first, &l.gate, false)
            .await
            .is_err()
    );
    assert_eq!(
        events(&mut l.db, "X", false).await?,
        std::slice::from_ref(&first)
    );
    for who in ["X", "Y", "X"] {
        let lost = who == "X" && !events(&mut l.db, "Y", false).await?.is_empty();
        assert_eq!(
            apply(&mut l.db, &mut sink, who, &first, &l.gate, lost).await?,
            "applied"
        );
    }
    sqlx::raw_sql(
        "SELECT subscribe(1,'Z',1,ARRAY['head.promoted','revision.revoked','quality.changed']);
        SELECT subscribe(1,'shadow',1,ARRAY['head.promoted','revision.revoked'])",
    )
    .execute(&mut l.db)
    .await?;
    for who in ["Z", "shadow"] {
        assert!(events(&mut l.db, who, false).await?.is_empty());
        assert_eq!(
            events(&mut l.db, who, true).await?,
            std::slice::from_ref(&first)
        );
        let r = apply(&mut l.db, &mut sink, who, &first, &l.gate, false).await;
        assert_eq!(r.is_ok(), who == "Z");
    }
    // Return to the same snapshot at a later generation. The original event stays stale.
    sqlx::query("INSERT INTO lib_snapshot(snap,rev,reader,build_key,state,inventory) SELECT 'middle',rev,reader,sha256('middle'),'building','unknown' FROM lib_snapshot WHERE snap=$1")
        .bind(&a.snap).execute(&mut l.db).await?;
    sqlx::raw_sql("INSERT INTO lib_part(snap,part,ordinal,locator,acl,state,reason,blocks,proof) VALUES('middle','other',0,'{}','acl','gap','test',0,sha256('gap'));
        SELECT seal(1,'middle',sha256('mid'),sha256('inv'),1)").execute(&mut l.db).await?;
    for (prev, next) in [(&*a.snap, "middle"), ("middle", &*a.snap)] {
        sqlx::query("SELECT promote(1,$1,$2,$3)")
            .bind(&a.rev)
            .bind(next)
            .bind(prev)
            .execute(&mut l.db)
            .await?;
    }
    let ids = events(&mut l.db, "Z", false).await?;
    assert_eq!(ids.len(), 2);
    for who in ["X", "Y", "Z"] {
        for (eid, expected) in [(&ids[1], "applied"), (&ids[0], "stale"), (&first, "stale")] {
            assert_eq!(
                apply(&mut l.db, &mut sink, who, eid, &l.gate, false).await?,
                expected
            );
        }
    }
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM sink.effect WHERE space=$1::text::uuid")
            .bind(&l.space)
            .fetch_one(&mut sink)
            .await?,
        6
    );
    l.revoke().await?;
    let mut admin = connect(path, "postgres", "postgres").await?;
    let name = format!("restore{}", fasynthes_io::nonce()?);
    sqlx::query(&format!("CREATE DATABASE {name} TEMPLATE recipient_seed"))
        .execute(&mut admin)
        .await?;
    let mut fresh = connect(path, &name, "consumer").await?;
    for who in ["X", "Y", "Z"] {
        let replay = events(&mut l.db, who, true).await?;
        assert_eq!(replay.len(), 4);
        for id in replay.iter().rev() {
            apply(&mut l.db, &mut fresh, who, id, &l.gate, false).await?;
        }
        assert!(events(&mut l.db, who, false).await?.is_empty());
    }
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM sink.inbox")
            .fetch_one(&mut fresh)
            .await?,
        12
    );
    assert_eq!(
        query_scalar::<_, i64>(
            "SELECT count(*) FROM sink.effect WHERE result_ref='revision.revoked'"
        )
        .fetch_one(&mut fresh)
        .await?,
        3
    );
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM sink.effect")
            .fetch_one(&mut fresh)
            .await?,
        3
    );
    Ok(())
}
