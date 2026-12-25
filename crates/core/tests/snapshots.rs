//! Golden snapshot tests for `fasynthes-core` (insta-style; update via `FS_UPDATE_SNAPSHOTS=1`).
use fasynthes_core::hardening::PackageQuota;
use fasynthes_core::numbers::extract_numbers;
use fasynthes_core::ocr_plan::plan_ocr_layers;
use serde_json::{Value, json};
use std::path::PathBuf;

fn assert_snapshot(name: &str, value: &Value) {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/snapshots");
    let path = dir.join(format!("{name}.snap.json"));
    let rendered = serde_json::to_string_pretty(value).unwrap() + "\n";
    if std::env::var("FS_UPDATE_SNAPSHOTS").as_deref() == Ok("1") {
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(&path, &rendered).unwrap();
        return;
    }
    let expected = std::fs::read_to_string(&path).unwrap_or_else(|_| {
        panic!(
            "missing snapshot {} (run with FS_UPDATE_SNAPSHOTS=1)",
            path.display()
        )
    });
    assert_eq!(rendered, expected, "snapshot mismatch: {name}");
}

#[test]
fn snapshot_russian_numbers_extraction() {
    let sample = "Шкаф 600×400 мм, мощность 7,5 кВт, сумма 1 250,50 руб., НДС 22%";
    let extracted: Vec<Value> = extract_numbers(sample)
        .into_iter()
        .map(|n| json!({"raw": n.raw_lexeme, "value": n.value, "unit": n.unit, "dim": n.dimension_group}))
        .collect();
    assert_snapshot("numbers_extraction", &json!(extracted));
}

#[test]
fn snapshot_package_quotas() {
    let snap = json!({
        "training": PackageQuota::training(),
        "production": PackageQuota::production(),
    });
    assert_snapshot("package_quotas", &snap);
}

#[test]
fn snapshot_ocr_layer_plan() {
    let catalog = json!({"format": "pdf"});
    let pages = vec![
        json!({"part": "page1", "format": "pdf", "ordinal": 0}),
        json!({"part": "page2", "format": "pdf", "ordinal": 1}),
    ];
    let plan = plan_ocr_layers(&catalog, &pages, 16, "method_sha_fixed");
    assert_snapshot("ocr_layer_plan", &json!(plan));
}
