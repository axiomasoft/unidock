//! Typed serde models matching `schemas/host/v1/review-api.json` and `reference-snapshot/1`.

use serde::{Deserialize, Serialize};
use serde_json::Value;

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ReviewList {
    pub schema: String,
    pub total: usize,
    pub approved: usize,
    pub documents: Vec<ReviewListItem>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ReviewListItem {
    pub doc_id: String,
    #[serde(default)]
    pub group: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub original_path: Option<String>,
    pub format: String,
    pub family_id: String,
    pub status: String,
    pub human_verified: bool,
    pub reviewer: Option<String>,
    pub reviewed_at: Option<String>,
    pub generator: Option<String>,
    pub model: Option<String>,
    pub pages: usize,
    #[serde(default)]
    pub blocks: usize,
    pub gaps: usize,
    #[serde(default)]
    pub discrepancies: usize,
    #[serde(default)]
    pub source_sha: String,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ReviewDocument {
    #[serde(skip)]
    pub revision: String,
    pub schema: String,
    pub doc_id: String,
    #[serde(default)]
    pub group: String,
    pub format: String,
    pub has_original: bool,
    #[serde(default)]
    pub original_path: Option<String>,
    pub is_visual: bool,
    pub snapshot: ReferenceSnapshot,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ReferenceSnapshot {
    pub schema: String,
    pub snapshot_id: String,
    pub source_sha: String,
    pub family_id: String,
    pub cohort: String,
    pub status: String,
    pub provenance: SnapshotProvenance,
    #[serde(default)]
    pub global_modifiers: Vec<GlobalModifier>,
    pub pages: Vec<SnapshotPage>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct SnapshotProvenance {
    pub generator: String,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default)]
    pub reviewer: Option<String>,
    #[serde(default)]
    pub reviewed_at: Option<String>,
    #[serde(default)]
    pub human_verified: bool,
    #[serde(default)]
    pub review_notes: Option<String>,
    #[serde(default)]
    pub discrepancies: Vec<Value>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct GlobalModifier {
    pub kind: String,
    pub factor: String,
    pub scope: String,
    #[serde(default)]
    pub text: Option<String>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct SnapshotPage {
    pub page: usize,
    pub width_mpt: f64,
    pub height_mpt: f64,
    #[serde(default)]
    pub rotation: u32,
    #[serde(default)]
    pub global_modifiers: Vec<GlobalModifier>,
    #[serde(default)]
    pub blocks: Vec<SnapshotBlock>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct SnapshotBlock {
    pub block_id: String,
    pub role: String,
    pub bbox: [f64; 4],
    #[serde(default)]
    pub pdf_mpt: Option<[f64; 4]>,
    pub text: String,
    pub visibility: String,
    pub criticality: String,
    #[serde(default)]
    pub value_state: Option<String>,
    #[serde(default)]
    pub address_ref: Option<String>,
    #[serde(default)]
    pub table: Option<SnapshotTable>,
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
pub struct HiddenBand {
    pub row_start: usize,
    pub row_end: usize,
    pub row_count: usize,
    #[serde(default)]
    pub cell_count: usize,
    #[serde(default)]
    pub nonzero_count: usize,
    #[serde(default)]
    pub error_count: usize,
    pub kind: String,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct SnapshotTable {
    pub rows: usize,
    pub cols: usize,
    #[serde(default)]
    pub cells: Vec<TableCell>,
    #[serde(default)]
    pub hidden_bands: Vec<HiddenBand>,
    #[serde(default)]
    pub hidden_cols: Vec<usize>,
    #[serde(default)]
    pub hidden_col_cell_count: usize,
    #[serde(default)]
    pub print_area: Option<String>,
    #[serde(default)]
    pub source_rows: Option<usize>,
    #[serde(default)]
    pub source_cols: Option<usize>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct HiddenRowCell {
    #[serde(rename = "ref")]
    pub cell_ref: String,
    pub col: usize,
    pub text: String,
    #[serde(default, rename = "type")]
    pub cell_type: String,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct HiddenRowEntry {
    pub row: usize,
    #[serde(default)]
    pub hidden: bool,
    #[serde(default)]
    pub cells: Vec<HiddenRowCell>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct HiddenRowsResponse {
    pub schema: String,
    #[serde(default)]
    pub doc_id: String,
    pub part: String,
    pub row_start: usize,
    pub row_end: usize,
    pub total_rows: usize,
    #[serde(default)]
    pub offset: usize,
    #[serde(default)]
    pub truncated: bool,
    #[serde(default)]
    pub rows: Vec<HiddenRowEntry>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct TableCell {
    pub row: usize,
    pub col: usize,
    #[serde(default = "default_span")]
    pub rowspan: usize,
    #[serde(default = "default_span")]
    pub colspan: usize,
    pub text: String,
    #[serde(default)]
    pub critical: bool,
    #[serde(default)]
    pub value_state: Option<String>,
    #[serde(default)]
    pub address_ref: Option<String>,
}

fn default_span() -> usize {
    1
}

#[derive(Debug, Clone, Serialize)]
pub struct AmendmentEdit {
    pub page: usize,
    pub block_id: String,
    pub field: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub row: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub col: Option<usize>,
    pub value: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct AmendmentRequest {
    #[serde(skip)]
    pub revision: String,
    pub reviewer: String,
    pub edits: Vec<AmendmentEdit>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct AmendmentResponse {
    pub schema: String,
    pub doc_id: String,
    pub count: usize,
}

#[derive(Debug, Clone, Serialize)]
pub struct StatusRequest {
    #[serde(skip)]
    pub revision: String,
    pub status: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub review_scope: Option<String>,
    pub reviewer: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub notes: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub allow_with_discrepancies: Option<bool>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct StatusResponse {
    pub schema: String,
    pub doc_id: String,
    pub status: String,
    pub human_verified: bool,
    pub reviewer: String,
    #[serde(default)]
    pub reviewed_at: Option<String>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PreviewOverlays {
    pub schema: String,
    pub doc_id: String,
    pub total_pages: usize,
    #[serde(default)]
    pub pages: Vec<PreviewOverlayPage>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PreviewOverlayPage {
    pub page: usize,
    pub width_mpt: f64,
    pub height_mpt: f64,
    #[serde(default)]
    pub boxes: Vec<PreviewOverlayBox>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PreviewOverlayBox {
    pub block_id: String,
    pub snapshot_page: usize,
    #[serde(default)]
    pub row: Option<usize>,
    pub role: String,
    pub criticality: String,
    #[serde(default)]
    pub value_state: Option<String>,
    pub bbox: [f64; 4],
}
