mod support;

use anyhow::Result;
use fasynthes_core::PolicyGate;
use fasynthes_model::*;
use fasynthes_pg::blocks;
use fasynthes_pg::search::{Library, Lookup, Mode, stage};
use fasynthes_pg::{Cut, connect};
use serde_json::json;
use sqlx::{query, query_scalar};
use support::*;

fn text_command(key: &str, body: &[u8]) -> HostCommand {
    serde_json::from_value(json!({
        "v": 1,
        "delivery_key": key,
        "external": {
            "kind": "document",
            "object_key": key,
            "version_key": "1",
            "occurrence": "direct"
        },
        "version_no": 1,
        "origin": [],
        "acl": "acl",
        "bytes": body.len(),
        "sha": hash(body),
    }))
    .unwrap()
}

#[tokio::test]
async fn russian_trigram_numeric_chunks_grouping_and_tenant_blob() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let input = book()?;
    let c = text_command("ru_doc", &input);
    let r: Accepted = serde_json::from_value(
        lab.exchange(packet(&c, false), Some(input), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
    let (snap, _token) = blocks::start(
        &mut lab.db,
        &c,
        &r,
        &lab.gate.require(&c, "build")?,
        &lab.worker.ready()?,
    )
    .await?;
    let epoch = lab.gate.require(&c, "plan")?.epoch;
    let loc = json!({"part": "sheet1", "kind": "text"});
    blocks::plan(&mut lab.db, &snap, std::slice::from_ref(&loc), epoch).await?;
    let lease = blocks::claim(&mut lab.db, epoch, &format!("{snap}-sheet1")).await?;

    let row1 = json!({
        "row": 1,
        "text": "Поставка распределительных щитов 600×400 мм на сумму 1 200,50 руб. с учётом объёмов."
    });
    let row2 = json!({
        "row": 2,
        "text": "Итого по расчёту составляет 600,00 рублей. ГОСТ Р 51321-2007."
    });
    let p1 = blocks::put(
        &mut lab.db,
        &lease,
        0,
        &row1,
        &blocks::bounds(&row1),
        Cut::None,
    )
    .await?;
    let p2 = blocks::put(
        &mut lab.db,
        &lease,
        1,
        &row2,
        &blocks::bounds(&row2),
        Cut::None,
    )
    .await?;
    let proofs = vec![p1, p2];
    blocks::finish(&mut lab.db, &lease, &proofs, &loc, None).await?;
    blocks::seal(
        &mut lab.db,
        &snap,
        &r.rev,
        epoch,
        &json!({"count": 1, "inventory": "ru-test"}),
        false,
    )
    .await?;

    // Tag the document for namespace/label grouping.
    let lib_p = lab.gate.library()?;
    let lib = Library {
        permit: &lib_p,
        policy: &lab.gate,
    };
    lib.tag(
        &mut lab.db,
        &r.rev,
        ["domain".into(), "electro".into()],
        true,
        "tag1",
        true,
    )
    .await?;
    drop(lib_p);

    let staged = stage(&mut lab.db, &lab.gate).await?;
    let lib_p = lab.gate.library()?;
    let lib = Library {
        permit: &lib_p,
        policy: &lab.gate,
    };
    let generation = lib.publish(&mut lab.db, staged).await?;
    assert!(generation > 0);

    // 1. Russian stemming + ё -> е normalization (учёта vs учётом, расчёты vs расчёту).
    let ru_res = lib
        .lookup(
            &mut lab.db,
            &Lookup {
                term: "учет объемов".into(),
                mode: Mode::Russian,
                tag: Some(["domain".into(), "electro".into()]),
                limit: 10,
                min_value: None,
                max_value: None,
                trigram_threshold: None,
                ranked: true,
                include_chunks: true,
            },
            None,
        )
        .await?;
    assert!(ru_res["found"].as_u64().unwrap() >= 1);
    assert!(ru_res["hits"][0]["rank"].as_f64().unwrap() > 0.0);
    assert_eq!(ru_res["hits"][0]["source"], "lab");
    assert!(!ru_res["chunks"].as_array().unwrap().is_empty());

    // Wrong tag excludes the hit cleanly.
    let wrong_tag = lib
        .lookup(
            &mut lab.db,
            &Lookup {
                term: "учет".into(),
                mode: Mode::Russian,
                tag: Some(["domain".into(), "other".into()]),
                limit: 10,
                min_value: None,
                max_value: None,
                trigram_threshold: None,
                ranked: true,
                include_chunks: false,
            },
            None,
        )
        .await?;
    assert_eq!(wrong_tag["found"], 0);

    // 2. Trigram typo matching (OCR typo "распределителных" without soft sign).
    let trgm_res = lib
        .lookup(
            &mut lab.db,
            &Lookup {
                term: "распределителных щитов".into(),
                mode: Mode::Trigram,
                tag: None,
                limit: 10,
                min_value: None,
                max_value: None,
                trigram_threshold: Some(0.2),
                ranked: true,
                include_chunks: false,
            },
            None,
        )
        .await?;
    assert!(trgm_res["found"].as_u64().unwrap() >= 1);

    // 3. Normalized numeric index (1 200,50 -> 1200.50; 600,00 -> 600.00; 600×400 -> 600 & 400).
    let num_res = lib
        .lookup(
            &mut lab.db,
            &Lookup {
                term: "1 200,50".into(),
                mode: Mode::Numeric,
                tag: None,
                limit: 10,
                min_value: Some("1200.00".into()),
                max_value: Some("1201.00".into()),
                trigram_threshold: None,
                ranked: true,
                include_chunks: false,
            },
            None,
        )
        .await?;
    assert!(num_res["found"].as_u64().unwrap() >= 1);

    let obs_nums: Vec<String> = query_scalar(
        "SELECT value::text FROM srch_observation_number WHERE gen=$1 ORDER BY value, ordinal",
    )
    .bind(generation)
    .fetch_all(&mut lab.db)
    .await?;
    assert!(obs_nums.iter().any(|v| v == "1200.50"));
    assert!(obs_nums.iter().any(|v| v == "600.00"));
    assert!(obs_nums.iter().any(|v| v == "400"));

    // 4. Hybrid search combines Russian + trigram + numeric rank boost.
    let hyb = lib
        .lookup(
            &mut lab.db,
            &Lookup {
                term: "щит 1200,50".into(),
                mode: Mode::Hybrid,
                tag: None,
                limit: 10,
                min_value: None,
                max_value: None,
                trigram_threshold: Some(0.15),
                ranked: true,
                include_chunks: false,
            },
            None,
        )
        .await?;
    assert!(hyb["found"].as_u64().unwrap() >= 1);
    assert!(hyb["hits"][0]["rank"].as_f64().unwrap() >= 1.0);
    drop(lib_p);

    // 5. Verify per-tenant blob isolation (Harnik deduplication side-channel boundary).
    let shared_sha = sha(b"same-content-across-tenants");
    query(
        "INSERT INTO lib_tenant_blob(tenant,sha,bytes) VALUES('tenant_a',$1,27),('tenant_b',$1,27)",
    )
    .bind(&shared_sha)
    .execute(&mut lab.db)
    .await?;
    query("UPDATE lib_tenant_blob SET blocked=true WHERE tenant='tenant_a' AND sha=$1")
        .bind(&shared_sha)
        .execute(&mut lab.db)
        .await?;
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    let b_blocked: bool =
        query_scalar("SELECT blocked FROM lib_tenant_blob WHERE tenant='tenant_b' AND sha=$1")
            .bind(&shared_sha)
            .fetch_one(&mut admin)
            .await?;
    assert!(!b_blocked);
    Ok(())
}
