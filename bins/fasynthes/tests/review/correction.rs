use crate::helpers::*;
use crate::support::*;
use anyhow::Result;
use fasynthes_model::*;
use fasynthes_pg::{connect, local};
use serde_json::{Value, json};
use sqlx::{query, query_scalar};

pub(crate) async fn layered_correction() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let mut admin = connect(&l.socket, &l.fs, "postgres").await?;
    let (s, mut plan, g) = snapshot(&mut l, "before").await?;
    plan.windows[0].context.truncate(1);
    for reader in [Reader("first"), Reader("second")] {
        local::register(&mut l.db, &reader).await?;
    }
    let run = library!(l)
        .analyze(&mut l.db, "first", &plan, &Reader("first"), &g)
        .await?;
    let initial = library!(l).outcome(&mut l.db, &run, &g).await?;
    assert_eq!(
        initial["windows"][0]["outcomes"][0]["proposal"]["spelling"],
        "8"
    );
    let late: String = query_scalar("SELECT eid::text FROM wrk_event WHERE run=$1")
        .bind(&run)
        .fetch_one(&mut l.db)
        .await?;
    let second = library!(l)
        .analyze(&mut l.db, "other", &plan, &Reader("second"), &g)
        .await?;
    let analysis = actor!(l, "agent")
        .report(
            &mut l.db,
            &feedback(&second, "hypothesis", "analysis", "0,8"),
            &g,
        )
        .await?;
    let cmd = feedback(&run, "comma", "ocr", "0,8");
    let digit = actor!(l, "author").report(&mut l.db, &cmd, &g).await?;
    assert_eq!(
        actor!(l, "author").report(&mut l.db, &cmd, &g).await?,
        digit
    );
    assert!(
        actor!(l, "author")
            .report(&mut l.db, &feedback(&run, "comma", "ocr", "9"), &g)
            .await
            .is_err()
    );
    assert!(library!(l).outcome(&mut l.db, &run, &g).await.is_err());
    let mut sink = connect(&l.socket, &l.sink, "consumer").await?;
    assert_eq!(
        fasynthes_pg::delivery::apply(&mut l.db, &mut sink, "X", &late, &l.gate, false).await?,
        "stale"
    );
    assert_eq!(l.count("SELECT count(*) FROM rev_amendment").await?, 2);
    assert_eq!(
        l.count("SELECT count(*) FROM pol_affected_node WHERE node='*'")
            .await?,
        0
    );
    let ids = [digit.clone(), analysis.clone()];
    assert!(
        decide(&mut l, &ids, &s, None, "checking", &g)
            .await
            .is_err()
    );
    sqlx::raw_sql(
        "INSERT INTO rev_reviewer VALUES('lab','human');
      INSERT INTO rev_provenance SELECT sha,'demo','synthetic',sha256('source') FROM lib_blob",
    )
    .execute(&mut admin)
    .await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &analysis, "general", "ocr", &g)
            .await?
    );
    decide(&mut l, &ids, &s, None, "checking", &g).await?;
    let (new, mut q, g2) = snapshot(&mut l, "after").await?;
    assert!(
        decide(&mut l, &ids[..1], &s, Some(&new), "fixed", &g)
            .await
            .is_err()
    );
    for _ in 0..2 {
        decide(&mut l, &ids, &s, Some(&new), "fixed", &g).await?;
    }
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "ocr", &g)
            .await?
    );
    let grant="INSERT INTO rev_training_permission(grant_id,issue,purpose,processor,source,issuer,proof,expires)
        VALUES($1,$2,$3,'ocr','lab','owner',sha256('permission'),clock_timestamp()+interval '1 hour')";
    assert!(
        query(grant)
            .bind("f")
            .bind(&digit)
            .bind("general")
            .execute(&mut l.db)
            .await
            .is_err()
    );
    query(grant)
        .bind("g")
        .bind(&digit)
        .bind("general")
        .execute(&mut admin)
        .await?;
    assert!(
        actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "ocr", &g)
            .await?
    );
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "other", &g)
            .await?
    );
    assert!(
        actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "ocr", &[])
            .await
            .is_err()
    );
    for cohort in ["regression", "evaluation", "unknown", "synthetic"] {
        query("UPDATE rev_provenance SET cohort=$1")
            .bind(cohort)
            .execute(&mut admin)
            .await?;
        assert_eq!(
            actor!(l, "human")
                .eligible(&mut l.db, &digit, "general", "ocr", &g)
                .await?,
            cohort == "synthetic"
        );
    }
    query(grant)
        .bind("invalidated")
        .bind(&analysis)
        .bind("general")
        .execute(&mut admin)
        .await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &analysis, "general", "ocr", &g)
            .await?
    );
    query(&grant.replace("+interval", "-interval"))
        .bind("expired")
        .bind(&digit)
        .bind("other")
        .execute(&mut admin)
        .await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &digit, "other", "ocr", &g)
            .await?
    );
    let technical = q.clone();
    q.windows[0].context.truncate(1);
    let corrected = library!(l)
        .analyze(&mut l.db, "corrected", &q, &Reader("second"), &g2)
        .await?;
    let checked = library!(l).outcome(&mut l.db, &corrected, &g2).await?;
    assert_eq!(
        checked["windows"][0]["outcomes"][0]["proposal"]["spelling"],
        "0,8"
    );
    let total = library!(l)
        .analyze(&mut l.db, "with_note", &technical, &Reader("second"), &g2)
        .await?;
    // The host computes just its affected projection. The library only sees the digest.
    let bill = library!(l).outcome(&mut l.db, &total, &g2).await?;
    let win = &bill["windows"][0];
    let lexeme = win["outcomes"][0]["proposal"]["spelling"].as_str().unwrap();
    let tenths = lexeme.replace(',', "").parse::<i64>()?;
    let revision = json!({"unit":"thousands","amount":tenths*1000/10,"rule":"scale-v2"});
    let eid: String = query_scalar("SELECT eid::text FROM wrk_event WHERE run=$1")
        .bind(&total)
        .fetch_one(&mut l.db)
        .await?;
    fasynthes_pg::delivery::apply(&mut l.db, &mut sink, "X", &eid, &l.gate, false).await?;
    let impact = json!({"run":total,"snap":new,"inputs":win["observations"],"profile":bill["scope"]["method"]});
    let proof = digest(&json!([impact, revision]));
    query("INSERT INTO sink.feedback VALUES($1::text::uuid,'X','unit',$2,$3,$4,$5,$6)")
        .bind(&l.space)
        .bind(&eid)
        .bind(win["outcomes"][0]["id"].as_str())
        .bind(impact)
        .bind(&revision)
        .bind(&proof)
        .execute(&mut sink)
        .await?;
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM sink.pending_feedback")
            .fetch_one(&mut sink)
            .await?,
        1
    );
    let note = actor!(l, "host")
        .report(
            &mut l.db,
            &feedback(&total, "unit", "consumer", &hex::encode(&proof)),
            &g2,
        )
        .await?;
    let one = std::slice::from_ref(&note);
    decide(&mut l, one, &new, None, "checking", &g2).await?;
    decide(&mut l, one, &new, None, "fixed", &g2).await?;
    let fixed: String =
        query_scalar("SELECT eid::text FROM pol_quality_change WHERE issue=$1 AND state='fixed'")
            .bind(&note)
            .fetch_one(&mut l.db)
            .await?;
    for lost in [true, false] {
        fasynthes_pg::delivery::apply(&mut l.db, &mut sink, "X", &fixed, &l.gate, lost).await?;
    }
    assert_eq!(
        query_scalar::<_, Value>("SELECT result FROM sink.revised")
            .fetch_one(&mut sink)
            .await?["amount"],
        800
    );
    assert_eq!(
        query_scalar::<_, i64>("SELECT count(*) FROM sink.pending_feedback")
            .fetch_one(&mut sink)
            .await?,
        0
    );
    query(grant)
        .bind("h")
        .bind(&note)
        .bind("lab")
        .execute(&mut admin)
        .await?;
    assert!(
        actor!(l, "human")
            .eligible(&mut l.db, &note, "lab", "ocr", &g2)
            .await?
    );
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &note, "general", "ocr", &g2)
            .await?
    );
    query(grant)
        .bind("domain")
        .bind(&note)
        .bind("general")
        .execute(&mut admin)
        .await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &note, "general", "ocr", &g2)
            .await?
    );
    let recovered = actor!(l, "human")
        .pixel_example(&mut l.db, &digit, "general", "ocr", &g)
        .await?;
    assert_eq!(recovered["proposal"], "0,8");
    assert_eq!(recovered["pixels"]["tile_sha"], hash(hex::decode(DIGIT)?));
    assert_eq!(
        recovered["pixels"]["pixels_sha"],
        hash(hex::decode(recovered["pixels"]["rgb"].as_str().unwrap())?)
    );
    assert_eq!(
        recovered["observation"]["inputs"]["p317"]["address"]["snap"],
        s
    );
    assert_eq!(
        actor!(l, "human")
            .pixel_example(&mut l.db, &note, "lab", "ocr", &g2)
            .await?["proposal"],
        hex::encode(&proof)
    );
    assert!(
        actor!(l, "human")
            .pixel_example(&mut l.db, &digit, "general", "other", &g)
            .await
            .is_err()
    );
    assert_eq!(l.count("SELECT count(*) FROM lib_head").await?, 1);
    std::fs::write(l.gate.0.join("restricted"), "p492-poppler\n")?;
    assert!(library!(l).outcome(&mut l.db, &total, &g2).await.is_err());
    assert!(
        actor!(l, "human")
            .eligible(&mut l.db, &note, "lab", "ocr", &g2)
            .await
            .is_err()
    );
    assert!(
        actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "ocr", &g)
            .await?
    );
    assert_eq!(
        library!(l).outcome(&mut l.db, &corrected, &g2).await?,
        checked
    );
    assert!(
        actor!(l, "human")
            .pixel_example(&mut l.db, &note, "lab", "ocr", &g2)
            .await
            .is_err()
    );
    // Checkpoint for the isolated PITR drill. Never run on a client database.
    if std::env::var_os("FS_PITR_CID").is_some() {
        let dir = std::path::PathBuf::from(std::env::var("FS_PITR_DIR")?);
        let file = std::fs::read_dir(&l.files.root)?.next().unwrap()?;
        std::fs::copy(file.path(), dir.join("original"))?;
        std::fs::write(dir.join("pair"), format!("{} {}", l.fs, l.sink))?;
        query("SELECT pg_create_restore_point('before_denial')")
            .execute(&mut admin)
            .await?;
    }
    query("INSERT INTO rev_training_revocation VALUES('g','owner',sha256('stop'))")
        .execute(&mut admin)
        .await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &digit, "general", "ocr", &g)
            .await?
    );
    assert!(
        actor!(l, "human")
            .pixel_example(&mut l.db, &digit, "general", "ocr", &g)
            .await
            .is_err()
    );
    std::fs::write(l.gate.0.join("restricted"), "")?;
    decide(&mut l, one, &new, None, "withdrawn", &g2).await?;
    assert!(
        !actor!(l, "human")
            .eligible(&mut l.db, &note, "lab", "ocr", &g2)
            .await?
    );
    assert!(
        library!(l)
            .outcome(&mut l.db, &corrected, &g2)
            .await
            .is_err()
    );
    assert_eq!(l.count("SELECT count(*) FROM wrk_attempt").await?, 0);
    println!(
        "G14–17 synthetic 317 8 -> 0,8; 492 separate context, late event stale, no paid attempts"
    );
    Ok(())
}

pub(crate) async fn missing_basis_and_history() -> Result<()> {
    for missing in [true, false] {
        let mut l = Lab::new(false).await?;
        let mut admin = connect(&l.socket, &l.fs, "postgres").await?;
        query("INSERT INTO rev_reviewer VALUES('lab','human')")
            .execute(&mut admin)
            .await?;
        let (s, q, g) = snapshot(&mut l, "old").await?;
        local::register(&mut l.db, &Reader("first")).await?;
        let run = library!(l)
            .analyze(&mut l.db, "initial", &q, &Reader("first"), &g)
            .await?;
        let head = if missing {
            s.clone()
        } else {
            let (new, _, _) = snapshot(&mut l, "checked").await?;
            query("SELECT promote(1,rev,$1,$2) FROM lib_snapshot WHERE snap=$2")
                .bind(&new)
                .bind(&s)
                .execute(&mut l.db)
                .await?;
            new
        };
        let issue = actor!(l, "reporter")
            .report(&mut l.db, &feedback(&run, "late", "ocr", "0,8"), &g)
            .await?;
        let ids = [issue];
        if missing {
            query("UPDATE lib_replica SET state='lost' WHERE state='held'")
                .execute(&mut l.db)
                .await?;
            assert!(
                decide(&mut l, &ids, &head, None, "checking", &g)
                    .await
                    .is_err()
            );
            decide(&mut l, &ids, &head, None, "blocked", &g).await?;
            assert!(
                decide(&mut l, &ids, &head, Some(&head), "fixed", &g)
                    .await
                    .is_err()
            );
            assert!(library!(l).outcome(&mut l.db, &run, &g).await.is_err());
        } else {
            decide(&mut l, &ids, &head, None, "checking", &g).await?;
            assert!(
                decide(&mut l, &ids, &s, Some(&head), "fixed", &g)
                    .await
                    .is_err()
            );
            decide(&mut l, &ids, &head, Some(&head), "fixed", &g).await?;
            assert_eq!(
                l.count("SELECT count(*) FROM wrk_event WHERE kind='head.promoted'")
                    .await?,
                2
            );
            assert_eq!(l.count("SELECT count(*) FROM rev_review_action WHERE action='fixed' AND details->>'historical_superseded'='true'").await?,1);
            assert!(
                query("SELECT promote(1,rev,$1,$2) FROM lib_head")
                    .bind(&s)
                    .bind(&head)
                    .execute(&mut l.db)
                    .await
                    .is_err()
            );
        }
    }
    Ok(())
}
