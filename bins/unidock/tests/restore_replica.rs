mod support;
use anyhow::Result;
use sqlx::{Connection, query, query_scalar};
use std::fs;
use support::*;

#[tokio::test]
async fn build_does_not_mark_lost_on_foreign_volume() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let receipt = l.accept(false).await?;
    let name: String = query_scalar("SELECT object_id::text FROM lib_replica")
        .fetch_one(&mut l.db)
        .await?;
    fs::remove_file(l.files.root.join(&name))?;
    fs::write(l.files.root.join("space"), "foreign")?;
    let result = unidock_cli::Runtime {
        db: &mut l.db,
        files: &l.files,
        worker: &l.worker,
        policy: &l.gate,
    }
    .build(&command(false), &receipt, false)
    .await;
    assert!(result.is_err());
    assert_eq!(
        l.count("SELECT count(*) FROM lib_replica WHERE state='held'")
            .await?,
        1
    );
    Ok(())
}

#[tokio::test]
async fn only_guarded_restore_can_change_lost_to_held() -> Result<()> {
    let mut l = Lab::new(false).await?;
    l.accept(false).await?;
    query("UPDATE lib_replica SET state='lost'")
        .execute(&mut l.db)
        .await?;
    for forged in [false, true] {
        let mut tx = l.db.begin().await?;
        if forged {
            query("SET LOCAL fs.restore_replica = 'on'")
                .execute(&mut *tx)
                .await?;
        }
        assert!(
            query("UPDATE lib_replica SET state='held'")
                .execute(&mut *tx)
                .await
                .is_err()
        );
        tx.rollback().await?;
    }
    let restored: bool = query_scalar(
        "SELECT fs.restore_replica(g.epoch,g.space,r.object_id,r.sha,b.bytes)
        FROM lib_replica r JOIN lib_blob b USING(sha) CROSS JOIN lib_gate g",
    )
    .fetch_one(&mut l.db)
    .await?;
    assert!(restored);
    Ok(())
}

#[tokio::test]
async fn only_the_original_can_repair_a_lost_replica() -> Result<()> {
    use std::os::unix::fs::symlink;
    use unidock_cli::replica::{restore, verify};
    let mut l = Lab::new(false).await?;
    l.accept(false).await?;
    let name: String = query_scalar("SELECT object_id::text FROM lib_replica")
        .fetch_one(&mut l.db)
        .await?;
    let root = &l.files.root;
    let marker = root.join("space");
    let file = root.join(&name);
    let backup = l.tmp.path().join("saved");
    fs::rename(&file, &backup)?;
    assert!(verify(&mut l.db, root, false).await.is_err());
    let other = l.tmp.path().join("marker");
    fs::write(&other, &l.space)?;
    symlink(&other, &marker)?;
    assert!(verify(&mut l.db, root, false).await.is_err());
    fs::remove_file(&marker)?;
    fs::write(&marker, "wrong")?;
    assert!(verify(&mut l.db, root, true).await.is_err());
    let held = "SELECT count(*) FROM lib_replica WHERE state='held'";
    assert_eq!(query_scalar::<_, i64>(held).fetch_one(&mut l.db).await?, 1);
    fs::write(&marker, &l.space)?;
    assert!(verify(&mut l.db, root, false).await.is_err());
    assert_eq!(query_scalar::<_, i64>(held).fetch_one(&mut l.db).await?, 0);
    assert!(restore(&mut l.db, root, 1, &name).await.is_err());
    symlink(&backup, &file)?;
    assert!(restore(&mut l.db, root, 1, &name).await.is_err());
    fs::remove_file(&file)?;
    fs::write(&file, b"short")?;
    assert!(restore(&mut l.db, root, 1, &name).await.is_err());
    let mut wrong = book()?;
    *wrong.last_mut().unwrap() ^= 1;
    fs::write(&file, wrong)?;
    assert!(restore(&mut l.db, root, 1, &name).await.is_err());
    fs::rename(backup, file)?;
    assert!(verify(&mut l.db, root, true).await.is_err());
    assert!(restore(&mut l.db, root, 2, &name).await.is_err());
    fs::write(&marker, "wrong")?;
    assert!(restore(&mut l.db, root, 1, &name).await.is_err());
    fs::write(&marker, &l.space)?;
    restore(&mut l.db, root, 1, &name).await?;
    assert!(restore(&mut l.db, root, 1, &name).await.is_err());
    verify(&mut l.db, root, true).await?;
    assert_eq!(
        l.count(
            "SELECT count(*) FROM lib_audit a JOIN lib_replica r USING(object_id)
        WHERE a.action='restore_replica' AND a.proof=r.sha AND r.state='held' AND a.epoch=1"
        )
        .await?,
        1
    );
    let address = l.build(false, false).await?;
    assert_eq!(l.cell(false, &address).await?["cache"]["lexeme"], "600");
    Ok(())
}
