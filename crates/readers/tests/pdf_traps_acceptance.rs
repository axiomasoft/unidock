//! Acceptance tests over the 10 synthetic PDF traps in `tests/fixtures/pdf_traps/`.
#![cfg(feature = "pdf")]
use serde_json::Value;
use std::path::PathBuf;
use std::time::Instant;

fn trap_bytes(name: &str) -> Vec<u8> {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/pdf_traps")
        .join(name);
    std::fs::read(&p).unwrap_or_else(|e| panic!("failed to read {}: {e}", p.display()))
}

fn scan_pdf(bytes: &[u8]) -> (Value, Vec<Value>) {
    use unidock_reader_api::Reader;
    let mut scratch = vec![0u8; 65_536];
    let reader = unidock_readers::Office::new(&mut scratch);
    let mut records = Vec::new();
    let mut inv = Value::Null;
    let _end = reader
        .visit(bytes, &mut |ev| {
            match ev["op"].as_str() {
                Some("Inventory") => inv = ev["data"].clone(),
                Some("Block") => {
                    for r in unidock_model::records(&ev["data"]) {
                        records.push(r.clone());
                    }
                }
                _ => {}
            }
            Ok(())
        })
        .expect("reader.visit() should not panic");
    (inv, records)
}

#[test]
fn traps_01_02_03_bombs_and_jbig2_handled_fast() {
    let t0 = Instant::now();
    let (_, r1) = scan_pdf(&trap_bytes("01_flate_bomb.pdf"));
    assert!(
        t0.elapsed().as_millis() < 250,
        "flate bomb took {:?}",
        t0.elapsed()
    );
    assert_eq!(r1[0]["operator_gap"], "limit");

    let t1 = Instant::now();
    let (_, r2) = scan_pdf(&trap_bytes("02_xobject_cycle_dag.pdf"));
    assert!(
        t1.elapsed().as_millis() < 50,
        "cycle took {:?}",
        t1.elapsed()
    );
    assert_eq!(r2[0]["operator_gap"], "limit");

    let (_, r3) = scan_pdf(&trap_bytes("03_jbig2_lossy_and_bomb.pdf"));
    assert_eq!(r3[0]["jbig2_lossy_substitution_risk"], true);
}

#[test]
fn trap_04_ocmd_ve_resolves_without_gap() {
    let (_, recs) = scan_pdf(&trap_bytes("04_ocmd_ve_hidden_layer.pdf"));
    let ops = &recs[0]["operators"];
    assert_eq!(ops["text_ops"], 2);
    assert_eq!(ops["hidden_oc_text_ops"], 2);
    assert!(ops.get("gaps").is_none(), "unexpected gaps: {ops}");
    assert_eq!(recs[0]["annotations"]["hidden"], 1);
}

#[test]
fn trap_06_vector_table_grid_exact_segments_and_speed() {
    let t0 = Instant::now();
    let (_, recs) = scan_pdf(&trap_bytes("06_vector_table_grid.pdf"));
    let elapsed_ms = t0.elapsed().as_millis();
    assert!(elapsed_ms <= 50, "vector extraction took {elapsed_ms} ms");
    let ops = &recs[0]["operators"];
    assert_eq!(ops["channel_a_status"], "ok");
    let segs = ops["channel_a_segments"].as_array().unwrap();
    let h_count = segs.iter().filter(|s| s["o"] == "H").count();
    let v_count = segs.iter().filter(|s| s["o"] == "V").count();
    // 5 horizontal strokes + 3 vertical strokes + 1 vertical thin_fill = 9 exact grid rules.
    assert_eq!(h_count, 5, "segs: {segs:?}");
    assert_eq!(v_count, 4, "segs: {segs:?}");
    assert!(segs.iter().any(|s| s["k"] == "thin_fill" && s["o"] == "V"));
}

#[test]
fn trap_07_cad_overflow_degrades_and_collects_shx() {
    let (_, recs) = scan_pdf(&trap_bytes("07_cad_vector_overflow_and_shx.pdf"));
    let ops = &recs[0]["operators"];
    assert_eq!(ops["channel_a_status"], "unobserved");
    assert_eq!(recs[0]["annotations"]["pdfshx_mode"], 1);
    assert_eq!(
        recs[0]["annotations"]["shx_comments"][0]["text"],
        "DN100 PN16"
    );
}

#[test]
fn trap_08_four_channel_attachments_sanitization_and_url_block() {
    let (inv, _) = scan_pdf(&trap_bytes("08_attachments_and_external_ref.pdf"));
    let pdf = &inv["inventory"][0]["pdf"];
    let files = pdf["files"].as_array().unwrap();
    assert_eq!(files.len(), 4, "files: {files:?}");
    let channels: Vec<&str> = files.iter().filter_map(|f| f["channel"].as_str()).collect();
    assert!(channels.contains(&"embedded_files"));
    assert!(channels.contains(&"collection"));
    assert!(channels.contains(&"file_attachment_annot"));
    assert!(channels.contains(&"associated_files"));
    assert!(files.iter().any(|f| f["sanitized_name"] == "data.bin"));
    assert!(
        pdf["gaps"]
            .as_array()
            .unwrap()
            .iter()
            .any(|g| g == "external_file_ref_blocked")
    );
}

#[test]
fn trap_09_sig_shadow_acroform_and_xfa_xxe() {
    let (inv, _) = scan_pdf(&trap_bytes("09_sig_shadow_attack_acroform_xfa.pdf"));
    let pdf = &inv["inventory"][0]["pdf"];
    let sigs = pdf["forms_and_sigs"]["signatures"].as_array().unwrap();
    assert_eq!(sigs[0]["status"], "SHADOW_ATTACK_SUSPECTED");
    let gaps = pdf["gaps"].as_array().unwrap();
    assert!(gaps.iter().any(|g| g == "acroform_v_ap_mismatch"));
    assert!(gaps.iter().any(|g| g == "pdf_xfa_dynamic_form"));
    assert!(gaps.iter().any(|g| g == "xfa_xxe_blocked"));
}

#[test]
fn trap_10_oversized_a1_smart_dpi_tiling_and_tr3() {
    let (_, recs) = scan_pdf(&trap_bytes("10_oversized_a1_and_tr3_injection.pdf"));
    let ops = &recs[0]["operators"];
    assert_eq!(ops["tr3_class"], "hidden_text_injection");
    assert_eq!(ops["smart_dpi_plan"]["mode"], "tiled");
    assert!(ops["smart_dpi_plan"]["tile_count"].as_u64().unwrap() >= 4);
}
