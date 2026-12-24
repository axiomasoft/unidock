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
        l.count("SELECT count(*) FROM delivery WHERE ack IS NOT NULL")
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
    sqlx::query("INSERT INTO snapshot(snap,rev,reader,build_key,state,inventory) SELECT 'next',rev,reader,sha256('next'),'building','unknown' FROM snapshot WHERE snap=$1").bind(&a.snap).execute(&mut *tx).await?;
    sqlx::raw_sql("INSERT INTO part(snap,part,ordinal,locator,acl,state,reason,blocks,proof) VALUES('next','other',0,'{}','acl','gap','synthetic',0,sha256('gap'));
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
