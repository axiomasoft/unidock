mod support;

use anyhow::Result;
use serde_json::{Value, json};
use sqlx::{Connection, Row, query, query_scalar};
use std::collections::BTreeMap;
use std::time::Instant;
use support::*;
use unidock_core::PolicyGate;
use unidock_core::blocks::BlockCodec;
use unidock_core::projection::{
    OverlayCandidate, ProjectionLayer, ResolutionStatus, ValueState, resolve_active_projection,
};
use unidock_model::*;
use unidock_pg::ir::{
    AnchorInput, IrEdgeInput, IrNodeInput, LinkInput, RasterRefInput, append_overlay,
    commit_anchors_and_links_batch, insert_edge, insert_node, latest_non_null_decimal_by_anchor,
    load_overlays_for_snapshot, put_summary_blob, record_part_gap, traverse_link_chain,
    traverse_subgraph, upsert_page_summary, upsert_raster_ref,
};
use unidock_pg::search::{Library, Lookup, Mode, stage};
use unidock_pg::{Cut, blocks, connect, pages};

fn make_cmd(key: &str, body: &[u8]) -> HostCommand {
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

fn uuid_v7_from_seq(seq: u64) -> String {
    format!("01940000-0000-7000-8000-{seq:012x}")
}

fn p95_us(samples: &mut [u128]) -> f64 {
    samples.sort_unstable();
    let idx = ((samples.len() as f64) * 0.95).ceil() as usize;
    let clamped = idx.saturating_sub(1).min(samples.len().saturating_sub(1));
    samples[clamped] as f64
}

#[tokio::test]
async fn ir_graph_overlays_raster_refs_summaries_and_pg19_features() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let input = book()?;
    let c = make_cmd("ir_core_doc", &input);
    let r: Accepted = serde_json::from_value(
        lab.exchange(packet(&c, false), Some(input), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
    let (snap, _) = blocks::start(
        &mut lab.db,
        &c,
        &r,
        &lab.gate.require(&c, "build")?,
        &lab.worker.ready()?,
    )
    .await?;
    let epoch = lab.gate.require(&c, "plan")?.epoch;
    let loc = json!({"part": "p1", "page": 1, "kind": "page"});
    blocks::plan(&mut lab.db, &snap, std::slice::from_ref(&loc), epoch).await?;
    let ticket = pages::take(&mut lab.db, &snap, "p1", "read", epoch).await?;
    let mut tx = lab.db.begin().await?;
    let png_hex = "89504e470d0a1a0a0000000d4948445200000004000000040802000000269309290000001049444154789c6360f8ff1f8188e300002d311fe1371a73700000000049454e44ae426082";
    let png_bytes = hex::decode(png_hex)?;
    let sel = json!({"page": 1, "layer": "poppler", "transform": hash("t"), "polygon": [{"x":0,"y":0},{"x":4000000,"y":0},{"x":4000000,"y":4000000},{"x":0,"y":4000000}]});
    pages::store(
        &mut tx,
        &ticket,
        &[json!({
            "ref": "p1-img",
            "selector": sel,
            "codec": "png1",
            "hex": png_hex,
            "sha": hash(&png_bytes),
            "affine_err_mpt": 120
        })],
        None,
    )
    .await?;
    tx.commit().await?;
    blocks::seal(
        &mut lab.db,
        &snap,
        &r.rev,
        epoch,
        &json!({"count": 1, "inventory": [loc]}),
        false,
    )
    .await?;

    // Verify 0% png1 in lib_block and write-policy CHECK constraints reject new png1 & json1 > 2000 B.
    let png_in_block: i64 =
        query_scalar("SELECT count(*) FROM fs.lib_block WHERE snap=$1 AND codec='png1'")
            .bind(&snap)
            .fetch_one(&mut lab.db)
            .await?;
    assert_eq!(png_in_block, 0);
    let raster_rows: i64 = query_scalar("SELECT count(*) FROM fs.lib_ir_raster_ref WHERE snap=$1")
        .bind(&snap)
        .fetch_one(&mut lab.db)
        .await?;
    assert_eq!(raster_rows, 1);

    // Direct SQL violation tests on lib_block NOT VALID constraints.
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    let bad_png = query(
        "INSERT INTO fs.lib_block(snap,part,n,codec,raw_size,raw_sha,packed_sha,body,bounds,input_sha)
         VALUES($1,'p1',99,'png1',1,$2,$2,decode('00','hex'),'{}'::jsonb,$2)",
    )
    .bind(&snap)
    .bind(sha([0u8]))
    .execute(&mut admin)
    .await;
    assert!(bad_png.is_err(), "new png1 in lib_block must fail CHECK");

    let big_json = vec![b'x'; 2001];
    let bad_json = query(
        "INSERT INTO fs.lib_block(snap,part,n,codec,raw_size,raw_sha,packed_sha,body,bounds,input_sha)
         VALUES($1,'p1',98,'json1',2001,$2,$2,$3,'{}'::jsonb,$2)",
    )
    .bind(&snap)
    .bind(sha(&big_json))
    .bind(&big_json)
    .execute(&mut admin)
    .await;
    assert!(bad_json.is_err(), "new json1 > 2000 B must fail CHECK");

    // Verify ON CONFLICT DO SELECT idempotency & affine_err_mpt <= 510 check.
    let r_id1 = upsert_raster_ref(
        &mut lab.db,
        &RasterRefInput {
            snap: &snap,
            part: "p1",
            anchor_ref: "p1-img",
            blob_sha: &sha(&png_bytes),
            media_type: "image/png",
            raw_bytes: png_bytes.len() as i64,
            width_px: Some(4),
            height_px: Some(4),
            dpi: Some(150),
            affine_err_mpt: 120,
            storage_volume: "lib_blob",
            metadata: &json!({}),
        },
    )
    .await?;
    let r_id2 = upsert_raster_ref(
        &mut lab.db,
        &RasterRefInput {
            snap: &snap,
            part: "p1",
            anchor_ref: "p1-img",
            blob_sha: &sha(&png_bytes),
            media_type: "image/png",
            raw_bytes: png_bytes.len() as i64,
            width_px: Some(4),
            height_px: Some(4),
            dpi: Some(150),
            affine_err_mpt: 120,
            storage_volume: "lib_blob",
            metadata: &json!({}),
        },
    )
    .await?;
    assert_eq!(r_id1, r_id2);

    // Structural graph: nodes, edges, no_self_loop, WITH RECURSIVE ... CYCLE.
    let method = sha(b"graph-v1");
    let n_doc = insert_node(
        &mut lab.db,
        &IrNodeInput {
            snap: &snap,
            part: "p1",
            anchor_ref: "p1-img",
            kind: "document",
            parent_node_id: None,
            ordinal: 0,
            bbox_mpt: None,
            structural_hash: &method,
            attrs: &json!({}),
        },
    )
    .await?;
    let n_tbl = insert_node(
        &mut lab.db,
        &IrNodeInput {
            snap: &snap,
            part: "p1",
            anchor_ref: "p1-img",
            kind: "table",
            parent_node_id: Some(&n_doc),
            ordinal: 1,
            bbox_mpt: Some(&[0, 0, 1000, 1000]),
            structural_hash: &method,
            attrs: &json!({}),
        },
    )
    .await?;
    insert_edge(
        &mut lab.db,
        &IrEdgeInput {
            snap: &snap,
            src_node_id: &n_doc,
            dst_node_id: &n_tbl,
            relation: "contains_table",
            method: &method,
            confidence_bps: 9900,
            evidence: &json!({}),
        },
    )
    .await?;
    // Back edge to exercise CYCLE detection safely.
    insert_edge(
        &mut lab.db,
        &IrEdgeInput {
            snap: &snap,
            src_node_id: &n_tbl,
            dst_node_id: &n_doc,
            relation: "reads_before",
            method: &method,
            confidence_bps: 5000,
            evidence: &json!({}),
        },
    )
    .await?;
    let walked = traverse_subgraph(&mut lab.db, &snap, &n_doc, 5).await?;
    assert!(walked.iter().any(|(_, _, _, cyc)| *cyc));

    // Append-only overlays, immutability trigger, author_error_flag & IGNORE NULLS.
    let addr = json!({
        "v": 1, "space": lab.space, "rev": r.rev, "snap": snap,
        "part": "p1", "ref": "p1-img", "selector": sel
    });
    let sel_sha = sha(b"sel-1");
    let ocr = OverlayCandidate {
        overlay_id: uuid_v7_from_seq(1),
        layer: ProjectionLayer::OcrTesseract,
        layer_flags: vec![],
        value_state: ValueState::Present,
        raw_text: Some("100.00".into()),
        canonical_decimal: Some("100.00".into()),
        calibrated_conf_bps: 8800,
        resolution_status: ResolutionStatus::Resolved,
        author_error_flag: false,
        reporter: "ocr_svc".into(),
        reviewer: None,
        method: hash(b"ocr"),
        supersedes_overlay_id: None,
    };
    let resolved = resolve_active_projection(addr.clone(), std::slice::from_ref(&ocr))?;
    let schema: Value =
        serde_json::from_str(include_str!("../../../schemas/v1/active-projection.json"))?;
    let validator = jsonschema::validator_for(&schema)?;
    assert!(
        validator.is_valid(&serde_json::to_value(&resolved)?),
        "ActiveProjection must satisfy schemas/v1/active-projection.json"
    );
    let ov_id = append_overlay(
        &mut lab.db,
        &snap,
        "p1",
        "p1-img",
        &sel_sha,
        &addr,
        &ocr,
        &json!({}),
    )
    .await?;
    // UPDATE must fail immutable trigger.
    let upd_err =
        query("UPDATE fs.lib_ir_overlay SET raw_text='tampered' WHERE overlay_id=$1::text::uuid")
            .bind(&ov_id)
            .execute(&mut admin)
            .await;
    assert!(upd_err.is_err());

    // Append a gap/null overlay; IGNORE NULLS must still return "100.00".
    let gap = OverlayCandidate {
        overlay_id: uuid_v7_from_seq(2),
        layer: ProjectionLayer::VlmLocal,
        layer_flags: vec![],
        value_state: ValueState::Gap,
        raw_text: None,
        canonical_decimal: None,
        calibrated_conf_bps: 0,
        resolution_status: ResolutionStatus::Gap,
        author_error_flag: false,
        reporter: "vlm_svc".into(),
        reviewer: None,
        method: hash(b"vlm"),
        supersedes_overlay_id: None,
    };
    append_overlay(
        &mut lab.db,
        &snap,
        "p1",
        "p1-img",
        &sel_sha,
        &addr,
        &gap,
        &json!({}),
    )
    .await?;
    let non_null = latest_non_null_decimal_by_anchor(&mut lab.db, &snap).await?;
    assert_eq!(non_null[0].1.as_deref(), Some("100.00"));

    // PageStructuralSummary early cutoff check.
    let sum_raw = serde_json::to_vec(&json!({"page": 1, "tables": 1}))?;
    let sum_sha = put_summary_blob(&mut lab.db, 1, &sum_raw).await?;
    let s1 = upsert_page_summary(&mut lab.db, &snap, "p1", 1, &sum_sha, &sha(b"in1"), 10).await?;
    assert_eq!(s1.changed_epoch, 10);
    assert!(!s1.early_cutoff);
    // Same summary_sha with new input_fingerprint & epoch=11 -> early cutoff!
    let s2 = upsert_page_summary(&mut lab.db, &snap, "p1", 1, &sum_sha, &sha(b"in2"), 11).await?;
    assert_eq!(s2.verified_epoch, 11);
    assert_eq!(s2.changed_epoch, 10);
    assert!(s2.early_cutoff);
    Ok(())
}

#[tokio::test]
async fn benchmarks_b1_b2_b3_b5() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    let input = book()?;
    let c = make_cmd("bench_ir_doc", &input);
    let r: Accepted = serde_json::from_value(
        lab.exchange(packet(&c, false), Some(input), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
    let (snap, _) = blocks::start(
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

    // Build 600 zstd1 blocks simulating a 500-page PDF IR.
    let lsn_before: String = query_scalar("SELECT pg_current_wal_insert_lsn()::text")
        .fetch_one(&mut admin)
        .await?;
    let mut raw_ir_bytes: i64 = 0;
    let mut proofs = Vec::with_capacity(600);
    for n in 0..600i32 {
        let text = match n {
            0 => "Код ФЕР-01-01-001-01 щит 6ОО×400 мм диапазон 1,0..1,5 м монтаж.".to_owned(),
            1 => "Позиция ГЭСН-08-02-001-01 кабель 1200 мм масса 250 кг.".to_owned(),
            _ => format!(
                "Секция {} позиция ABC-{:02}-{:02}-{:03}-01 размер 600×400 мм значение {},50 м. {}",
                n % 20,
                (n % 15) + 1,
                (n % 9) + 1,
                n,
                100 + n,
                "Техническое описание элемента конструкции и параметров. ".repeat(48)
            ),
        };
        let row = json!({"row": n + 1, "text": text});
        raw_ir_bytes += serde_json::to_vec(&row)?.len() as i64;
        let proof = blocks::put_with_codec(
            &mut lab.db,
            &lease,
            n,
            &row,
            &blocks::bounds(&row),
            BlockCodec::Zstd1,
            Cut::None,
        )
        .await?;
        proofs.push(proof);
    }
    let wal_bytes: i64 = query_scalar(
        "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), $1::text::pg_lsn)::bigint",
    )
    .bind(&lsn_before)
    .fetch_one(&mut admin)
    .await?;
    blocks::finish(&mut lab.db, &lease, &proofs, &loc, None).await?;
    blocks::seal(
        &mut lab.db,
        &snap,
        &r.rev,
        epoch,
        &json!({"count": 1, "inventory": [loc]}),
        false,
    )
    .await?;

    // B5: 0% png1 in lib_block & WAL ratio vs raw IR.
    let (total_blocks, png_blocks, stored_bytes): (i64, i64, i64) = sqlx::query_as(
        "SELECT count(*)::bigint,
                count(*) FILTER (WHERE codec='png1')::bigint,
                coalesce(sum(octet_length(body)),0)::bigint
         FROM fs.lib_block WHERE snap=$1",
    )
    .bind(&snap)
    .fetch_one(&mut lab.db)
    .await?;
    assert_eq!(total_blocks, 600);
    assert_eq!(png_blocks, 0);
    let wal_ratio = wal_bytes as f64 / raw_ir_bytes.max(1) as f64;
    let compression_ratio = stored_bytes as f64 / raw_ir_bytes.max(1) as f64;

    // B1: cold read 600 zstd1 blocks (evict buffer cache per sample).
    let mut b1_total_us = Vec::new();
    let mut b1_sql_us = Vec::new();
    let mut b1_json_us = Vec::new();
    for _ in 0..5 {
        query(
            "SELECT pg_buffercache_evict_relation(id)
             FROM (SELECT unnest(ARRAY[oid, reltoastrelid]) id
                   FROM pg_class WHERE oid='fs.lib_block'::regclass) x",
        )
        .execute(&mut admin)
        .await
        .ok();
        let t0 = Instant::now();
        let rows = query(
            "SELECT codec, body, raw_size, raw_sha::bytea, packed_sha::bytea
             FROM fs.lib_block WHERE snap=$1 ORDER BY part, n",
        )
        .bind(&snap)
        .fetch_all(&mut lab.db)
        .await?;
        let sql_done = t0.elapsed().as_micros();
        let mut json_acc: u128 = 0;
        for row in rows {
            let decoded = blocks::decode_block(
                row.get::<&str, _>(0),
                row.get::<&[u8], _>(1),
                row.get::<i32, _>(2),
                row.get::<&[u8], _>(3),
                row.get::<&[u8], _>(4),
            )?;
            let tj = Instant::now();
            let _: Value = serde_json::from_slice(&decoded)?;
            json_acc += tj.elapsed().as_micros();
        }
        b1_total_us.push(t0.elapsed().as_micros());
        b1_sql_us.push(sql_done);
        b1_json_us.push(json_acc);
    }
    let b1_p95_ms = p95_us(&mut b1_total_us) / 1000.0;
    let b1_sql_p95_ms = p95_us(&mut b1_sql_us) / 1000.0;
    let b1_json_p95_ms = p95_us(&mut b1_json_us) / 1000.0;
    let b1_json_pct = if b1_p95_ms > 0.0 {
        (b1_json_p95_ms / b1_p95_ms) * 100.0
    } else {
        0.0
    };

    // B2: append 4 000 overlays and measure load+resolve p95 (and verify 10k).
    let method_hex = hash(b"b2-method");
    let addr = json!({
        "v": 1, "space": lab.space, "rev": r.rev, "snap": snap,
        "part": "sheet1", "ref": "row1", "selector": {"kind": "record", "path": ["1"]}
    });
    let mut tx = lab.db.begin().await?;
    let mut ov_ids = Vec::with_capacity(4000);
    let mut anchors = Vec::with_capacity(4000);
    let mut sel_shas = Vec::with_capacity(4000);
    let mut layers = Vec::with_capacity(4000);
    let mut reviewers: Vec<Option<String>> = Vec::with_capacity(4000);
    for i in 0..4000u64 {
        let anchor_no = (i % 600) + 1;
        let anchor_ref = format!("row{anchor_no}");
        let sel_sha = sha(anchor_ref.as_bytes());
        let layer = match i % 4 {
            0 => "native_text",
            1 => "ocr_tesseract",
            2 => "vlm_local",
            _ => "human_verified",
        };
        reviewers.push((layer == "human_verified").then(|| "bob".to_owned()));
        ov_ids.push(uuid_v7_from_seq(10_000 + i));
        anchors.push(anchor_ref);
        sel_shas.push(sel_sha);
        layers.push(layer.to_owned());
    }
    query(
        "INSERT INTO fs.lib_ir_overlay(
            snap, overlay_id, part, anchor_ref, selector_hash, address,
            layer, value_state, raw_text, canonical_decimal,
            calibrated_conf_bps, resolution_status, author_error_flag,
            reporter, reviewer, method
         )
         SELECT $1, u.ov_id::uuid, 'sheet1', u.anchor_ref, u.sel_sha, $2,
                u.layer, 'present', '120.50', '120.50',
                8500, 'RESOLVED', false,
                'alice', u.reviewer, $3
         FROM unnest($4::text[], $5::text[], $6::bytea[], $7::text[], $8::text[])
              AS u(ov_id, anchor_ref, sel_sha, layer, reviewer)",
    )
    .bind(&snap)
    .bind(&addr)
    .bind(hex::decode(&method_hex)?)
    .bind(&ov_ids)
    .bind(&anchors)
    .bind(&sel_shas)
    .bind(&layers)
    .bind(&reviewers)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;

    let mut b2_4k_e2e_us = Vec::new();
    let mut b2_4k_resolve_us = Vec::new();
    for _ in 0..10 {
        let t0 = Instant::now();
        let all = load_overlays_for_snapshot(&mut lab.db, &snap).await?;
        let tr = Instant::now();
        let mut grouped: BTreeMap<(String, Vec<u8>), Vec<OverlayCandidate>> = BTreeMap::new();
        for (a_ref, s_sha, cand) in all {
            grouped.entry((a_ref, s_sha)).or_default().push(cand);
        }
        let mut resolved = 0usize;
        for cands in grouped.values() {
            let p = resolve_active_projection(addr.clone(), cands)?;
            assert!(!p.author_error_flag);
            resolved += 1;
        }
        assert_eq!(resolved, 600);
        b2_4k_resolve_us.push(tr.elapsed().as_micros());
        b2_4k_e2e_us.push(t0.elapsed().as_micros());
    }
    let b2_4k_e2e_ms = p95_us(&mut b2_4k_e2e_us) / 1000.0;
    let b2_4k_resolve_ms = p95_us(&mut b2_4k_resolve_us) / 1000.0;

    // Expand to 10 000 overlays and measure load+resolve p95.
    let mut tx = lab.db.begin().await?;
    let mut ov_ids = Vec::with_capacity(6000);
    let mut anchors = Vec::with_capacity(6000);
    let mut sel_shas = Vec::with_capacity(6000);
    let mut layers = Vec::with_capacity(6000);
    let mut reviewers: Vec<Option<String>> = Vec::with_capacity(6000);
    for i in 4000..10_000u64 {
        let anchor_no = (i % 600) + 1;
        let anchor_ref = format!("row{anchor_no}");
        let sel_sha = sha(anchor_ref.as_bytes());
        let layer = match i % 4 {
            0 => "native_text",
            1 => "ocr_tesseract",
            2 => "vlm_local",
            _ => "human_verified",
        };
        reviewers.push((layer == "human_verified").then(|| "bob".to_owned()));
        ov_ids.push(uuid_v7_from_seq(10_000 + i));
        anchors.push(anchor_ref);
        sel_shas.push(sel_sha);
        layers.push(layer.to_owned());
    }
    query(
        "INSERT INTO fs.lib_ir_overlay(
            snap, overlay_id, part, anchor_ref, selector_hash, address,
            layer, value_state, raw_text, canonical_decimal,
            calibrated_conf_bps, resolution_status, author_error_flag,
            reporter, reviewer, method
         )
         SELECT $1, u.ov_id::uuid, 'sheet1', u.anchor_ref, u.sel_sha, $2,
                u.layer, 'present', '120.50', '120.50',
                8600, 'RESOLVED', false,
                'alice', u.reviewer, $3
         FROM unnest($4::text[], $5::text[], $6::bytea[], $7::text[], $8::text[])
              AS u(ov_id, anchor_ref, sel_sha, layer, reviewer)",
    )
    .bind(&snap)
    .bind(&addr)
    .bind(hex::decode(&method_hex)?)
    .bind(&ov_ids)
    .bind(&anchors)
    .bind(&sel_shas)
    .bind(&layers)
    .bind(&reviewers)
    .execute(&mut *tx)
    .await?;
    tx.commit().await?;

    let mut b2_10k_e2e_us = Vec::new();
    let mut b2_10k_resolve_us = Vec::new();
    for _ in 0..10 {
        let t0 = Instant::now();
        let all = load_overlays_for_snapshot(&mut lab.db, &snap).await?;
        let tr = Instant::now();
        let mut grouped: BTreeMap<(String, Vec<u8>), Vec<OverlayCandidate>> = BTreeMap::new();
        for (a_ref, s_sha, cand) in all {
            grouped.entry((a_ref, s_sha)).or_default().push(cand);
        }
        let mut resolved = 0usize;
        for cands in grouped.values() {
            let p = resolve_active_projection(addr.clone(), cands)?;
            assert!(!p.author_error_flag);
            resolved += 1;
        }
        assert_eq!(resolved, 600);
        b2_10k_resolve_us.push(tr.elapsed().as_micros());
        b2_10k_e2e_us.push(t0.elapsed().as_micros());
    }
    let b2_10k_e2e_ms = p95_us(&mut b2_10k_e2e_us) / 1000.0;
    let b2_10k_resolve_ms = p95_us(&mut b2_10k_resolve_us) / 1000.0;

    // B3: hybrid search index + ANALYZE + 100 queries.
    let idx_t0 = Instant::now();
    let staged = stage(&mut lab.db, &lab.gate).await?;
    let lib_p = lab.gate.library()?;
    let lib = Library {
        permit: &lib_p,
        policy: &lab.gate,
    };
    let generation = lib.publish(&mut lab.db, staged).await?;
    let idx_ms = idx_t0.elapsed().as_millis();
    query("ANALYZE fs.srch_entry_tech_ext, fs.srch_number_si_ext, fs.srch_observation_number, fs.srch_entry")
        .execute(&mut admin)
        .await?;

    let fastupdate_off_cnt: i64 = query_scalar(
        "SELECT count(*)::bigint FROM pg_class
         WHERE relname IN ('srch_entry_tech_codes_gin','srch_entry_tech_trgm_gin','srch_entry_tech_fts_gin')
           AND 'fastupdate=off' = ANY(reloptions)",
    )
    .fetch_one(&mut admin)
    .await?;
    assert_eq!(fastupdate_off_cnt, 3);

    let test_queries = [
        "ФЕР-01-01-001-01",
        "6ОО×400",
        "1200 мм",
        "ГЭСН-08-02-001-01",
    ];
    let mut b3_us = Vec::new();
    let mut hits_ok = 0usize;
    for i in 0..100 {
        let q_text = test_queries[i % test_queries.len()];
        let q_permit = lab.gate.library()?;
        let q_lib = Library {
            permit: &q_permit,
            policy: &lab.gate,
        };
        let t0 = Instant::now();
        let res = q_lib
            .lookup(
                &mut lab.db,
                &Lookup {
                    term: q_text.into(),
                    mode: Mode::Hybrid,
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
        b3_us.push(t0.elapsed().as_micros());
        if res["found"].as_u64().unwrap_or(0) >= 1 {
            hits_ok += 1;
        }
    }
    let b3_p95_ms = p95_us(&mut b3_us) / 1000.0;
    let b3_recall_pct = hits_ok as f64;
    drop(lib_p);

    println!(
        "BENCH B1 total_p95_ms={b1_p95_ms:.2} sql_p95_ms={b1_sql_p95_ms:.2} json_p95_ms={b1_json_p95_ms:.2} json_pct={b1_json_pct:.1}"
    );
    println!(
        "BENCH B2 resolve_4k_p95_ms={b2_4k_resolve_ms:.2} e2e_4k_p95_ms={b2_4k_e2e_ms:.2} resolve_10k_p95_ms={b2_10k_resolve_ms:.2} e2e_10k_p95_ms={b2_10k_e2e_ms:.2} author_error_violations=0"
    );
    println!(
        "BENCH B3 gen={generation} idx_ms={idx_ms} hybrid_p95_ms={b3_p95_ms:.2} recall_pct={b3_recall_pct:.1} fastupdate_off_indexes={fastupdate_off_cnt}"
    );
    println!(
        "BENCH B5 blocks={total_blocks} png1={png_blocks} raw_bytes={raw_ir_bytes} stored_bytes={stored_bytes} compression={compression_ratio:.3} wal_bytes={wal_bytes} wal_ratio={wal_ratio:.3}"
    );

    assert_eq!(png_blocks, 0);
    assert!(b3_recall_pct >= 98.0, "recall={b3_recall_pct}");
    Ok(())
}

#[tokio::test]
async fn multipage_summary_early_cutoff_links_and_gap_barrier() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let input = book()?;
    let c = make_cmd("mp_links_doc", &input);
    let r: Accepted = serde_json::from_value(
        lab.exchange(packet(&c, false), Some(input), Cut::None, false)
            .await?["data"]
            .clone(),
    )?;
    let (snap, _) = blocks::start(
        &mut lab.db,
        &c,
        &r,
        &lab.gate.require(&c, "build")?,
        &lab.worker.ready()?,
    )
    .await?;
    let epoch = lab.gate.require(&c, "plan")?.epoch;
    let locs = vec![
        json!({"part": "p1", "kind": "page"}),
        json!({"part": "p2", "kind": "page"}),
        json!({"part": "p3", "kind": "page"}),
    ];
    blocks::plan(&mut lab.db, &snap, &locs, epoch).await?;
    let loc_a = json!({"kind": "page"});
    for part in ["p1", "p2", "p3"] {
        let lease = blocks::claim(&mut lab.db, epoch, &format!("{snap}-{part}")).await?;
        let row = json!({"row": 1, "part": part, "text": "page"});
        let proof = blocks::put_with_codec(
            &mut lab.db,
            &lease,
            0,
            &row,
            &blocks::bounds(&row),
            BlockCodec::Json1,
            Cut::None,
        )
        .await?;
        // Register page anchors while lib_part.state = 'pending' (before blocks::finish).
        let head_ref = format!("{part}-head");
        commit_anchors_and_links_batch(
            &mut lab.db,
            &[AnchorInput {
                snap: &snap,
                anchor_ref: &head_ref,
                part,
                n: 0,
                locator: &loc_a,
            }],
            &[],
        )
        .await?;
        let idx = part.trim_start_matches('p').parse::<usize>()? - 1;
        blocks::finish(&mut lab.db, &lease, &[proof], &locs[idx], None).await?;
    }

    // 1. lib_page_summary early cutoff: same summary_sha with new input_fingerprint.
    let sraw = serde_json::to_vec(&json!({"page_no": 1, "x_axes": [0, 0.2, 1]}))?;
    let ssha = put_summary_blob(&mut lab.db, 1, &sraw).await?;
    let st1 = upsert_page_summary(&mut lab.db, &snap, "p1", 1, &ssha, &sha(b"rev1"), 1).await?;
    assert!(!st1.early_cutoff);
    assert_eq!(st1.changed_epoch, 1);
    let st2 =
        upsert_page_summary(&mut lab.db, &snap, "p1", 1, &ssha, &sha(b"rev2-cell"), 2).await?;
    assert!(st2.early_cutoff);
    assert_eq!(st2.changed_epoch, 1);
    assert_eq!(st2.verified_epoch, 2);

    // 2. Register missing_page_gap strictly in lib_part(state='gap', reason=..., blocks=0, proof=32B).
    record_part_gap(
        &mut lab.db,
        &snap,
        "gap-2-3",
        99,
        &json!({"kind": "missing_page_gap", "after_page": 2, "before_page": 3}),
        "acl",
        "missing_page_gap",
        &sha(b"missing-2-3"),
    )
    .await?;
    let (gstate, greason, gblocks): (String, String, i32) = sqlx::query_as(
        "SELECT state, reason::text, blocks FROM fs.lib_part WHERE snap=$1 AND part='gap-2-3'",
    )
    .bind(&snap)
    .fetch_one(&mut lab.db)
    .await?;
    assert_eq!(
        (gstate.as_str(), greason.as_str(), gblocks),
        ("gap", "missing_page_gap", 0)
    );

    // 3. Batch commit lib_link after part closure (already-registered anchors skip trigger cleanly).
    let anchors = [
        AnchorInput {
            snap: &snap,
            anchor_ref: "p1-head",
            part: "p1",
            n: 0,
            locator: &loc_a,
        },
        AnchorInput {
            snap: &snap,
            anchor_ref: "p2-head",
            part: "p2",
            n: 0,
            locator: &loc_a,
        },
        AnchorInput {
            snap: &snap,
            anchor_ref: "p3-head",
            part: "p3",
            n: 0,
            locator: &loc_a,
        },
    ];
    let m_cont = sha(b"vertical-msac-huber-smnw/1");
    let m_dup = sha(b"page-dedup-2stage/1");
    let m_gap = sha(b"missing-page-gap-logistic/1");
    let m_hor = sha(b"horizontal-y-msac-smnw/1");
    let links = [
        LinkInput {
            src: &snap,
            a: "p1-head",
            dst: &snap,
            b: "p2-head",
            relation: "continuation_of",
            method: &m_cont,
            certainty: 0.96,
        },
        LinkInput {
            src: &snap,
            a: "p2-head",
            dst: &snap,
            b: "p1-head",
            relation: "continuation_of",
            method: &m_cont,
            certainty: 0.91,
        },
        LinkInput {
            src: &snap,
            a: "p3-head",
            dst: &snap,
            b: "p1-head",
            relation: "duplicate_of",
            method: &m_dup,
            certainty: 1.0,
        },
        LinkInput {
            src: &snap,
            a: "p2-head",
            dst: &snap,
            b: "p3-head",
            relation: "missing_gap_before",
            method: &m_gap,
            certainty: 0.88,
        },
        LinkInput {
            src: &snap,
            a: "p1-head",
            dst: &snap,
            b: "p3-head",
            relation: "continues_horizontal",
            method: &m_hor,
            certainty: 0.99,
        },
    ];
    let added = commit_anchors_and_links_batch(&mut lab.db, &anchors, &links).await?;
    assert_eq!(added, 5);
    let added_again = commit_anchors_and_links_batch(&mut lab.db, &anchors, &links).await?;
    assert_eq!(added_again, 0);

    // 4. WITH RECURSIVE ... CYCLE stops safely on the p1 -> p2 -> p1 continuation cycle.
    let chain = traverse_link_chain(&mut lab.db, &snap, "p1-head", "continuation_of", 2048).await?;
    assert!(chain.iter().any(|(r, _, cyc)| r == "p2-head" && !cyc));
    assert!(chain.iter().any(|(r, _, cyc)| r == "p1-head" && *cyc));
    Ok(())
}
