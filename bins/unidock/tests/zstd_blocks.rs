mod support;

use anyhow::Result;
use serde_json::{Value, json};
use sqlx::{query, query_scalar};
use support::*;
use unidock_cli::Runtime;
use unidock_core::PolicyGate;
use unidock_model::*;
use unidock_pg::blocks::{self, BlockCodec, decode_block};
use unidock_pg::search::{Library, Lookup, Mode, stage};
use unidock_pg::{Cut, connect};

fn make_command(key: &str, bytes: &[u8]) -> HostCommand {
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
        "bytes": bytes.len(),
        "sha": hash(bytes),
    }))
    .unwrap()
}

#[tokio::test]
async fn zstd1_coexists_with_json1_and_measures_exp5() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let input = book()?;
    let c_json = make_command("doc_json1", &input);
    let c_zstd = make_command("doc_zstd1", &input);

    let r_json: Accepted = serde_json::from_value(
        lab.exchange(
            packet(&c_json, false),
            Some(input.clone()),
            Cut::None,
            false,
        )
        .await?["data"]
            .clone(),
    )?;
    let r_zstd: Accepted = serde_json::from_value(
        lab.exchange(
            packet(&c_zstd, false),
            Some(input.clone()),
            Cut::None,
            false,
        )
        .await?["data"]
            .clone(),
    )?;

    let mut admin = connect(&lab.socket, &lab.fs, "postgres").await?;
    let lsn_before_json: String = query_scalar("SELECT pg_current_wal_insert_lsn()::text")
        .fetch_one(&mut admin)
        .await?;
    let snap_json = Runtime {
        db: &mut lab.db,
        worker: &lab.worker,
        files: &lab.files,
        policy: &lab.gate,
    }
    .build_with_codec(&c_json, &r_json, false, BlockCodec::Json1)
    .await?;
    let wal_json: i64 = query_scalar(
        "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), $1::text::pg_lsn)::bigint",
    )
    .bind(&lsn_before_json)
    .fetch_one(&mut admin)
    .await?;

    let lsn_before_zstd: String = query_scalar("SELECT pg_current_wal_insert_lsn()::text")
        .fetch_one(&mut admin)
        .await?;
    let snap_zstd = Runtime {
        db: &mut lab.db,
        worker: &lab.worker,
        files: &lab.files,
        policy: &lab.gate,
    }
    .build_with_codec(&c_zstd, &r_zstd, false, BlockCodec::Zstd1)
    .await?;
    let wal_zstd: i64 = query_scalar(
        "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), $1::text::pg_lsn)::bigint",
    )
    .bind(&lsn_before_zstd)
    .fetch_one(&mut admin)
    .await?;

    let json_stats: (i64, i64, i64) = sqlx::query_as(
        "SELECT count(*)::bigint, coalesce(sum(raw_size),0)::bigint, coalesce(sum(octet_length(body)),0)::bigint
         FROM lib_block WHERE snap=$1 AND codec='json1'",
    )
    .bind(&snap_json)
    .fetch_one(&mut lab.db)
    .await?;
    let json_auto_zstd_stats: (i64, i64, i64) = sqlx::query_as(
        "SELECT count(*)::bigint, coalesce(sum(raw_size),0)::bigint, coalesce(sum(octet_length(body)),0)::bigint
         FROM lib_block WHERE snap=$1 AND codec='zstd1'",
    )
    .bind(&snap_json)
    .fetch_one(&mut lab.db)
    .await?;
    let zstd_stats: (i64, i64, i64) = sqlx::query_as(
        "SELECT count(*)::bigint, coalesce(sum(raw_size),0)::bigint, coalesce(sum(octet_length(body)),0)::bigint
         FROM lib_block WHERE snap=$1 AND codec='zstd1'",
    )
    .bind(&snap_zstd)
    .fetch_one(&mut lab.db)
    .await?;
    // Policy enforces inline json1 <= 2000 B; larger blocks requested as json1 auto-upgrade to zstd1.
    assert!(json_stats.0 > 0);
    assert!(json_auto_zstd_stats.0 > 0);
    assert_eq!(json_stats.0 + json_auto_zstd_stats.0, zstd_stats.0);
    assert_eq!(json_stats.1 + json_auto_zstd_stats.1, zstd_stats.1);
    assert_eq!(json_stats.1, json_stats.2);

    // Read both legacy json1 and new zstd1 snapshots via blocks::row, blocks::read, blocks::search.
    let (part_j, anchor_j): (String, String) = sqlx::query_as(
        "SELECT part::text, ref::text FROM lib_anchor WHERE snap=$1 ORDER BY part, n LIMIT 1",
    )
    .bind(&snap_json)
    .fetch_one(&mut lab.db)
    .await?;
    let (part_z, anchor_z): (String, String) = sqlx::query_as(
        "SELECT part::text, ref::text FROM lib_anchor WHERE snap=$1 ORDER BY part, n LIMIT 1",
    )
    .bind(&snap_zstd)
    .fetch_one(&mut lab.db)
    .await?;
    let a_json = Address {
        v: 1,
        space: lab.space.clone(),
        rev: r_json.rev.clone(),
        snap: snap_json.clone(),
        part: part_j.clone(),
        anchor: anchor_j.clone(),
        selector: Selector { cell: "A1".into() },
    };
    let a_zstd = Address {
        v: 1,
        space: lab.space.clone(),
        rev: r_zstd.rev.clone(),
        snap: snap_zstd.clone(),
        part: part_z.clone(),
        anchor: anchor_z.clone(),
        selector: Selector { cell: "A1".into() },
    };
    let p_j = lab.gate.require(&c_json, "read")?;
    let row_j = blocks::row(&mut lab.db, &p_j, &c_json, &a_json).await?;
    let cell_j = blocks::read(&mut lab.db, &p_j, &c_json, &a_json).await?;
    drop(p_j);

    let p_z = lab.gate.require(&c_zstd, "read")?;
    let row_z = blocks::row(&mut lab.db, &p_z, &c_zstd, &a_zstd).await?;
    let cell_z = blocks::read(&mut lab.db, &p_z, &c_zstd, &a_zstd).await?;
    assert_eq!(row_j, row_z);
    assert_eq!(cell_j, cell_z);
    let hits_z = blocks::search(&mut lab.db, &p_z, &c_zstd, &a_zstd, "1").await?;
    assert!(hits_z["hits"].is_array());
    drop(p_z);

    // Full-text search indexing & lookup across both json1 and zstd1 snapshots.
    let staged = stage(&mut lab.db, &lab.gate).await?;
    let lib_p = lab.gate.library()?;
    let lib = Library {
        permit: &lib_p,
        policy: &lab.gate,
    };
    let generation = lib.publish(&mut lab.db, staged).await?;
    assert!(generation > 0);
    let lookup_res = lib
        .lookup(
            &mut lab.db,
            &Lookup {
                term: "1".into(),
                mode: Mode::Literal,
                tag: None,
                limit: 50,
                min_value: None,
                max_value: None,
                trigram_threshold: None,
                ranked: false,
                include_chunks: false,
            },
            None,
        )
        .await?;
    assert!(lookup_res["found"].as_u64().unwrap_or(0) >= 2);
    drop(lib_p);

    // Verify table/TOAST size metadata and emit EXP-5 report to target/reports/.
    let storage_sizes: Value = query_scalar(
        "SELECT jsonb_build_object(
            'total_bytes', pg_total_relation_size(oid),
            'toast_bytes', pg_total_relation_size(reltoastrelid)
         ) FROM pg_class WHERE oid='fs.lib_block'::regclass",
    )
    .fetch_one(&mut admin)
    .await?;
    let report = json!({
        "experiment": "EXP-5",
        "blocks_per_snapshot": json_stats.0,
        "raw_bytes": json_stats.1,
        "json1_stored_bytes": json_stats.2,
        "zstd1_stored_bytes": zstd_stats.2,
        "json1_wal_bytes": wal_json,
        "zstd1_wal_bytes": wal_zstd,
        "block_relation": storage_sizes,
    });
    let report_dir =
        std::path::Path::new(concat!(env!("CARGO_MANIFEST_DIR"), "/../../target/reports"));
    std::fs::create_dir_all(report_dir)?;
    std::fs::write(
        report_dir.join("exp5-zstd1.json"),
        serde_json::to_vec_pretty(&report)?,
    )?;

    // Ensure non-empty check passes via sqlx query.
    let total_blocks: i64 = query_scalar("SELECT count(*) FROM lib_block")
        .fetch_one(&mut lab.db)
        .await?;
    assert_eq!(
        total_blocks,
        json_stats.0 + json_auto_zstd_stats.0 + zstd_stats.0
    );
    query("SELECT 1").execute(&mut admin).await?;
    Ok(())
}

#[test]
fn zstd1_decoder_rejects_corruption_and_bombs() {
    let raw = br#"{"v":1,"row":1,"cells":{}}"#.repeat(40);
    let packed = blocks::encode_block(BlockCodec::Zstd1, &raw).unwrap();
    assert!(packed.len() < raw.len());
    let raw_sha = sha(&raw);
    let packed_sha = sha(&packed);
    let ok = decode_block("zstd1", &packed, raw.len() as i32, &raw_sha, &packed_sha).unwrap();
    assert_eq!(ok, raw);

    // Bit flip in packed payload -> Corrupt.
    let mut bad = packed.clone();
    bad[0] ^= 0xff;
    let err = decode_block("zstd1", &bad, raw.len() as i32, &raw_sha, &sha(&bad)).unwrap_err();
    assert_eq!(Error::from_anyhow(&err), Some(Error::Corrupt));

    // Wrong raw_size -> Corrupt.
    let err = decode_block(
        "zstd1",
        &packed,
        (raw.len() - 1) as i32,
        &raw_sha,
        &packed_sha,
    )
    .unwrap_err();
    assert_eq!(Error::from_anyhow(&err), Some(Error::Corrupt));

    // Decompression bomb (> MAX_RAW_BLOCK_BYTES) -> Corrupt.
    let huge = vec![b'A'; 1_200_000];
    let bomb = zstd::bulk::compress(&huge, 3).unwrap();
    let bomb_sha = sha(&bomb);
    let err = decode_block("zstd1", &bomb, huge.len() as i32, &sha(&huge), &bomb_sha).unwrap_err();
    assert_eq!(Error::from_anyhow(&err), Some(Error::Corrupt));
}
