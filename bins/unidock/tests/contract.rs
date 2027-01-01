mod support;
use anyhow::Result;
use serde_json::{Value, json};
use support::*;
use unidock_model::*;
use unidock_pg::{Cut, blocks::decode_block, connect, version};

async fn decoded_blocks(db: &mut sqlx::PgConnection, part: Option<&str>) -> Result<Vec<Value>> {
    use sqlx::Row;
    let rows = match part {
        Some(p) => {
            sqlx::query(
                "SELECT codec, body, raw_size, raw_sha::bytea, packed_sha::bytea
                 FROM lib_block WHERE part=$1 ORDER BY n",
            )
            .bind(p)
            .fetch_all(db)
            .await?
        }
        None => {
            sqlx::query(
                "SELECT codec, body, raw_size, raw_sha::bytea, packed_sha::bytea
                 FROM lib_block ORDER BY part, n",
            )
            .fetch_all(db)
            .await?
        }
    };
    rows.into_iter()
        .map(|r| {
            let raw = decode_block(
                r.try_get::<&str, _>(0)?,
                r.try_get::<&[u8], _>(1)?,
                r.try_get::<i32, _>(2)?,
                r.try_get::<&[u8], _>(3)?,
                r.try_get::<&[u8], _>(4)?,
            )?;
            Ok(serde_json::from_slice(&raw)?)
        })
        .collect()
}
#[test]
fn contracts() -> Result<()> {
    let mut c = command(false);
    c.validate()?;
    assert_eq!(
        hex::encode(c.fingerprint()),
        "ed006c30b4adee1dc2a3631798e4a48f08a52cf6ec0d7523f0b39d403ee9a139"
    );
    c.external.occurrence = "other".into();
    assert!(c.validate().is_err());
    let mut c = command(true);
    c.origin.push(c.origin[0].clone());
    c.origin[1].ordinal = 4;
    assert!(c.validate().is_err());
    assert_eq!(coordinate("XFD1048576")?, (16384, 1048576));
    for k in ["XFE1", "A0", "XFD1048577", "A+1", "a2", "A01"] {
        assert!(coordinate(k).is_err());
    }
    assert!(version(180000, "UTF8").is_err());
    assert!(version(190000, "LATIN1").is_err());
    Ok(())
}
#[tokio::test]
async fn roles_and_ready() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let mut ingress = connect(&l.socket, &l.fs, "ingress").await?;
    assert!(
        sqlx::query("SELECT * FROM lib_revision")
            .execute(&mut ingress)
            .await
            .is_err()
    );
    assert_eq!(
        l.count("SELECT count(*) FROM pg_tables WHERE schemaname='fs' AND tablename NOT IN ('lib_ocr_page','wrk_first_read','wrk_rebuild','wrk_read_retry','srch_index_member','srch_cursor','srch_contribution','rev_amendment','rev_review_action','rev_reviewer','rev_provenance','rev_training_permission','rev_training_revocation','srch_part_chunk','srch_observation_number','lib_tenant_blob','pol_extension_registration','pol_history','pol_tenant_gate','pol_stratum_certificate','pol_derived_artifact','pol_derived_lineage','pol_schema_cache','wrk_ocr_staging','srch_entry_stage','lib_ir_node','lib_ir_edge','lib_ir_overlay','lib_ir_raster_ref','lib_summary_blob','lib_page_summary','srch_entry_tech_ext','srch_number_si_ext') AND tablename !~ '^lib_ir_(node|edge|overlay|raster_ref)_p[0-9]{2}$'")
            .await?,
        48
    );
    for table in [
        "lib_ocr_page",
        "wrk_first_read",
        "wrk_rebuild",
        "wrk_read_retry",
        "srch_index_member",
        "srch_cursor",
        "srch_contribution",
        "rev_amendment",
        "rev_review_action",
        "rev_reviewer",
        "srch_part_chunk",
        "srch_observation_number",
        "lib_tenant_blob",
        "pol_extension_registration",
        "pol_history",
        "pol_tenant_gate",
        "wrk_ocr_staging",
        "srch_entry_stage",
        "lib_ir_node",
        "lib_ir_edge",
        "lib_ir_overlay",
        "lib_ir_raster_ref",
        "lib_summary_blob",
        "lib_page_summary",
        "srch_entry_tech_ext",
        "srch_number_si_ext",
        "pol_stratum_certificate",
        "pol_derived_artifact",
        "pol_derived_lineage",
        "pol_schema_cache",
    ] {
        assert!(
            sqlx::query(&format!("SELECT * FROM {table}"))
                .execute(&mut ingress)
                .await
                .is_err()
        );
        assert_eq!(l.count(&format!("SELECT count(*) FROM {table}")).await?, 0);
    }
    assert_eq!(l.count("SELECT count(*) FROM pg_proc WHERE proname='receive' AND has_function_privilege(oid,'EXECUTE')").await?,0);
    for table in [
        "rev_provenance",
        "rev_training_permission",
        "rev_training_revocation",
    ] {
        let sql = format!("SELECT * FROM {table}");
        assert!(sqlx::query(&sql).execute(&mut ingress).await.is_err());
        assert!(sqlx::query(&sql).execute(&mut l.db).await.is_err());
    }
    let manifest = l.worker.ready()?;
    for field in ["nonce", "binary_sha", "rss"] {
        let mut handshake = unidock_reader_api::hello(&l.worker.binary, "test");
        assert_eq!(manifest, handshake["manifest"]);
        match field {
            "nonce" => handshake["nonce"] = json!(""),
            "rss" => handshake["manifest"]["limits"]["rss"] = json!(0),
            _ => handshake["manifest"]["binary_sha"] = json!("invalid"),
        }
        let mut child = unidock_process::spawn(&l.worker.path, &l.worker.binary, &l.worker.work)?;
        unidock_reader_api::write(child.stdin.as_mut().unwrap(), &handshake)?;
        assert!(!child.wait()?.success());
    }
    std::fs::write(l.gate.0.join("denials"), b"incomplete")?;
    assert!(l.reconnect().await.is_err());
    Ok(())
}
#[tokio::test]
async fn shared_and_cache() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let input = synthetic(
        r#"<cols><col min="2" max="2" hidden="1"/></cols><sheetData>
 <row r="1"><c r="A1"><f t="shared" si="7" ref="A1:A3">B1</f><v>1.250</v></c>
 <c r="B1" t="e"><v>#N/A</v></c><c r="C1"/><c r="D1"><v/></c><c r="E1" t="str"><v/></c><c r="F1" t="s"><v>0</v></c></row>
 <row r="2"/><row r="3" hidden="1"><c r="A3"><f t="shared" si="7"/><v>3</v></c></row></sheetData>"#,
    )?;
    let c = synthetic_command(&input);
    let r = l
        .exchange(packet(&c, false), Some(input), Cut::None, false)
        .await?;
    let receipt: Accepted = serde_json::from_value(r["data"].clone())?;
    let snap = unidock_cli::Runtime {
        db: &mut l.db,
        worker: &l.worker,
        files: &l.files,
        policy: &l.gate,
    }
    .build(&c, &receipt, false)
    .await?;
    let data: Vec<Value> = decoded_blocks(&mut l.db, None).await?;
    let cells = &data[0]["cells"];
    for (name, state) in [
        ("A1", "present"),
        ("B1", "error"),
        ("C1", "absent"),
        ("D1", "empty"),
        ("E1", "empty_string"),
    ] {
        assert_eq!(cells[name]["cache"]["state"], state);
    }
    assert_eq!(cells["A1"]["cache"]["lexeme"], "1.250");
    assert_eq!(cells["B1"]["visibility"]["col"], true);
    assert_eq!(data[0]["strings"]["F1"], "test");
    assert_eq!(data[1]["cells"], json!({}));
    let cell = &data[2]["cells"]["A3"];
    assert_eq!(cell["visibility"]["row"], true);
    assert_eq!(cell["master_cell"], "A1");
    assert_eq!(cell["master_anchor"], "row1");
    use unidock_core::PolicyGate;
    use unidock_pg::blocks::read;
    let a = Address {
        v: 1,
        space: l.space.clone(),
        rev: receipt.rev,
        snap,
        part: "sheet1".into(),
        anchor: "row3".into(),
        selector: Selector { cell: "A3".into() },
    };
    assert_eq!(
        read(&mut l.db, &l.gate.require(&c, "read")?, &c, &a).await?,
        *cell
    );
    unidock_io::record(&l.gate.0.join("restricted"), b"row1\n")?;
    assert_eq!(
        read(&mut l.db, &l.gate.require(&c, "read")?, &c, &a)
            .await
            .unwrap_err()
            .to_string(),
        "gap"
    );
    Ok(())
}

#[test]
fn registry_and_wire_rejections() -> Result<()> {
    use unidock_reader_api::{manifest, read, validate_manifest};
    let spec = manifest(&hash("binary"));
    validate_manifest(&spec)?;
    for (key, value) in [
        ("abi", json!(2)),
        ("handlers", json!(["archive", "archive"])),
        ("formats", json!(["xlsx", "xlsx"])),
        ("requires", json!({"xlsx":["xlsx"]})),
        ("network", json!(true)),
    ] {
        let mut bad = spec.clone();
        bad[key] = value;
        assert!(validate_manifest(&bad).is_err());
    }
    let raw = br#"{"n":1,"n":1}"#;
    let frame = [&(raw.len() as u32).to_be_bytes()[..], raw].concat();
    assert!(read(&mut &frame[..]).is_err());
    assert!(read(&mut &frame[..5]).is_err());
    assert!(read(&mut &u32::MAX.to_be_bytes()[..]).is_err());
    Ok(())
}

#[tokio::test]
async fn empty_gap_and_shifted_cells() -> Result<()> {
    for (body, state, reason) in [
        ("<sheetData/>", "empty", "verified_empty"),
        ("<sheetData><row></sheetData>", "gap", "invalid_sheet"),
        (
            r#"<sheetData><row r="2"><c r="A2"><f t="shared" si="1"/></c></row></sheetData>"#,
            "gap",
            "formula_conflict",
        ),
        (
            r#"<sheetData><row><c r="Z1"><v>1.250</v></c><c><v>0</v></c><c r="AC1"><v>NaN</v></c></row></sheetData>"#,
            "stored",
            "",
        ),
    ] {
        let mut l = Lab::new(false).await?;
        let input = synthetic(body)?;
        let c = synthetic_command(&input);
        let response = l
            .exchange(packet(&c, false), Some(input), Cut::None, false)
            .await?;
        let r = serde_json::from_value(response["data"].clone())?;
        unidock_cli::Runtime {
            db: &mut l.db,
            worker: &l.worker,
            files: &l.files,
            policy: &l.gate,
        }
        .build(&c, &r, false)
        .await?;
        let (actual, why): (String, String) =
            sqlx::query_as("SELECT state,coalesce(reason::text,'') FROM lib_part")
                .fetch_one(&mut l.db)
                .await?;
        assert_eq!((actual.as_str(), why.as_str()), (state, reason));
        if state == "stored" {
            let row: Value = decoded_blocks(&mut l.db, None).await?.remove(0);
            assert_eq!(row["cells"]["Z1"]["cache"]["lexeme"], "1.250");
            assert_eq!(row["cells"]["AA1"]["cache"]["lexeme"], "0");
            assert!(row["cells"].get("AB1").is_none());
            assert_eq!(row["cells"]["AC1"]["cache"]["state"], "invalid");
        }
    }
    Ok(())
}

#[tokio::test]
async fn nested_docx() -> Result<()> {
    let mut l = Lab::new(false).await?;
    let xml = r#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:tbl><w:tr><w:tc><w:p><w:r><w:t>outer</w:t></w:r></w:p><w:tbl><w:tr><w:tc><w:p><w:ins><w:r><w:t>inner</w:t></w:r></w:ins></w:p></w:tc></w:tr></w:tbl></w:tc></w:tr></w:tbl></w:body></w:document>"#;
    let input = archive(&[
        (
            "[Content_Types].xml",
            r#"<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>"#,
        ),
        (
            "_rels/.rels",
            r#"<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>"#,
        ),
        ("word/document.xml", xml),
        ("word/embeddings/data.bin", "attachment"),
        (
            "word/header1.xml",
            r#"<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p><w:r><w:t>Header</w:t></w:r></w:p></w:hdr>"#,
        ),
    ])?;
    let c = synthetic_command(&input);
    let response = l
        .exchange(packet(&c, false), Some(input), Cut::None, false)
        .await?;
    let r = serde_json::from_value(response["data"].clone())?;
    let snap = unidock_cli::Runtime {
        db: &mut l.db,
        worker: &l.worker,
        files: &l.files,
        policy: &l.gate,
    }
    .build(&c, &r, false)
    .await?;
    assert_eq!(l.count("SELECT count(*) FROM lib_part WHERE locator->>'path'='word/embeddings/data.bin' AND state='gap' AND reason='unsupported_layer'").await?,1);
    let rows: Vec<Value> = decoded_blocks(&mut l.db, None).await?;
    assert_eq!(records(&rows[0])[0]["text"], "outer");
    assert_eq!(records(&rows[1])[0]["text"], "Header");
    let inner = records(&rows[0])
        .iter()
        .find(|r| r["text"] == "inner")
        .unwrap();
    let a = Address {
        v: 1,
        space: l.space.clone(),
        rev: r.rev,
        snap,
        part: "part1".into(),
        anchor: ref_key("part1", inner)?,
        selector: Selector {
            cell: String::new(),
        },
    };
    std::fs::rename(&l.files.root, l.tmp.path().join("detached"))?;
    use unidock_core::PolicyGate;
    let stored = unidock_pg::blocks::row(&mut l.db, &l.gate.require(&c, "read")?, &c, &a).await?;
    assert_eq!(
        stored["path"],
        "/document[1]/body[1]/tbl[1]/tr[1]/tc[1]/tbl[1]/tr[1]/tc[1]/p[1]/ins[1]/r[1]/t[1]"
    );
    let offsets = stored["range"].as_array().unwrap();
    assert_eq!(
        &xml[offsets[0].as_u64().unwrap() as usize..offsets[1].as_u64().unwrap() as usize],
        "<w:t>inner</w:t>"
    );
    Ok(())
}

#[tokio::test]
async fn typed_projection() -> Result<()> {
    use calamine::{Reader, Xlsx, open_workbook};
    use std::path::PathBuf;
    let input = PathBuf::from(std::env::var("FS_FIXTURE")?);
    let common = input.parent().unwrap();
    for name in ["MIX-XLSX-001", "SPEC-XLSX-002", "RATE-XLSX-001"] {
        let path = common.join(format!("{name}.xlsx"));
        let mut book: Xlsx<_> = open_workbook(&path)?;
        let mut l = Lab::new(false).await?;
        let data = std::fs::read(path)?;
        let c = synthetic_command(&data);
        let reply = l
            .exchange(packet(&c, false), Some(data), Cut::None, false)
            .await?;
        let r = serde_json::from_value(reply["data"].clone())?;
        unidock_cli::Runtime {
            db: &mut l.db,
            worker: &l.worker,
            files: &l.files,
            policy: &l.gate,
        }
        .build(&c, &r, false)
        .await?;
        let mut pairs = 0;
        for (i, title) in book.sheet_names().iter().enumerate() {
            let loc: Value = sqlx::query_scalar("SELECT locator FROM lib_part WHERE ordinal=$1")
                .bind(i as i64)
                .fetch_one(&mut l.db)
                .await?;
            assert_eq!(loc["name"], *title);
            let range = book.worksheet_range(title)?;
            let formulas = book.worksheet_formula(title)?;
            let rows: Vec<Value> =
                decoded_blocks(&mut l.db, Some(&format!("sheet{}", i + 1))).await?;
            for row in rows.iter().flat_map(records) {
                for (key, cell) in row["cells"].as_object().unwrap() {
                    let (x, y) = coordinate(key)?;
                    let at = (y - 1, x - 1);
                    if let Some(f) = cell["formula"]["source"].as_str() {
                        assert_eq!(formulas.get_value(at).map(String::as_str), Some(f));
                    }
                    if cell["cache"]["state"] == "present" {
                        let typed = range.get_value(at).unwrap();
                        let source = cell["cache"]["lexeme"].as_str().unwrap();
                        match cell["type"].as_str().unwrap() {
                            "s" => assert_eq!(row["strings"][key], typed.to_string()),
                            "n" => assert_eq!(
                                source.parse::<f64>()?,
                                typed.to_string().parse::<f64>()?
                            ),
                            _ => assert_eq!(source, typed.to_string()),
                        }
                        pairs += 1;
                    }
                }
            }
        }
        println!("typed {name} pairs={pairs}");
    }
    Ok(())
}
