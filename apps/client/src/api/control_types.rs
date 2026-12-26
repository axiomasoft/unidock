//! Typed serde models matching `schemas/host/v1/control-api.json`.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct AuditSummary {
    pub schema: String,
    pub available: bool,
    pub total: usize,
    pub passed: usize,
    pub failed: usize,
    #[serde(default)]
    pub by_format: BTreeMap<String, AuditFormatStats>,
    #[serde(default)]
    pub rows: Vec<AuditRow>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct AuditFormatStats {
    pub total: usize,
    #[serde(default)]
    pub passed: usize,
    #[serde(default)]
    pub failed: usize,
    #[serde(default)]
    pub missing_blocks: usize,
    #[serde(default)]
    pub critical_mismatches: usize,
    #[serde(default)]
    pub topology_diffs: usize,
    #[serde(default)]
    pub native_gaps: usize,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct AuditRow {
    pub code: String,
    pub format: String,
    #[serde(default)]
    pub ref_status: String,
    pub passed: bool,
    #[serde(default)]
    pub matched: usize,
    #[serde(default)]
    pub missing_blocks: usize,
    #[serde(default)]
    pub extra_blocks: usize,
    #[serde(default)]
    pub critical_mismatches: usize,
    #[serde(default)]
    pub topology_diffs: usize,
    #[serde(default)]
    pub native_gaps: Vec<String>,
    #[serde(default)]
    pub page_set_iou: Option<f64>,
    #[serde(default)]
    pub cdm: Option<f64>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ProvidersView {
    pub schema: String,
    pub config_schema: String,
    pub source_path: String,
    pub is_runtime_override: bool,
    pub cascade_scheme: String,
    pub preferred_agent: String,
    pub agent_grant: bool,
    pub pdf_ocr_enabled: bool,
    pub physical_deletion_enabled: bool,
    #[serde(default)]
    pub disabled_tools: Vec<String>,
    #[serde(default)]
    pub profiles: Vec<AgentProfileView>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct AgentProfileView {
    pub profile_id: String,
    pub driver: String,
    pub kind: String,
    pub enabled: bool,
    pub model: String,
    pub model_family: String,
    #[serde(default)]
    pub effort: Option<String>,
    pub privacy_tier: String,
    pub cost_tier: String,
    pub priority: u32,
    pub available: bool,
    #[serde(default)]
    pub unavailable_reason: Option<String>,
    #[serde(default)]
    pub hard_disabled: bool,
    #[serde(default)]
    pub capabilities: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct ProfileUpdateRequest {
    pub actor: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub enabled: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub effort: Option<String>,
}

#[derive(Debug, Clone, Serialize)]
pub struct SettingsUpdateRequest {
    pub actor: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub agent_grant: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pdf_ocr_enabled: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub physical_deletion_enabled: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cascade_scheme: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub preferred_agent: Option<String>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct BenchmarkMatrixView {
    pub schema: String,
    pub dry_run: bool,
    pub gold_approved_count: usize,
    pub total_snapshots: usize,
    pub formal_eval_ready: bool,
    #[serde(default)]
    pub report_path: Option<String>,
    #[serde(default)]
    pub combinations: Vec<BenchmarkComboView>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct BenchmarkComboView {
    pub id: String,
    pub local_ocr: String,
    pub agent_profile: String,
    pub task_id: String,
    #[serde(default)]
    pub driver: String,
    #[serde(default)]
    pub model: String,
    #[serde(default)]
    pub model_family: String,
    #[serde(default)]
    pub effort: Option<String>,
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub eligible: bool,
    #[serde(default)]
    pub failure_status: Option<String>,
    #[serde(default)]
    pub rejections: Vec<Vec<String>>,
}

#[derive(Debug, Clone, Serialize)]
pub struct BenchmarkRunRequest {
    pub actor: String,
    pub dry_run: bool,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct TrainingStatusView {
    pub schema: String,
    pub fixed_fallback_ocr: String,
    pub total_snapshots: usize,
    pub gold_verified: usize,
    pub silver: usize,
    pub disputed: usize,
    pub unique_families: usize,
    pub validation_cohort_count: usize,
    pub cohort_isolation_ok: bool,
    pub training_eligible_gold: usize,
    pub catalog_epoch: u64,
    #[serde(default)]
    pub registered_models: usize,
    #[serde(default)]
    pub branches: Vec<TrainingBranchView>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct TrainingBranchView {
    pub branch: String,
    pub model_name: String,
    pub contour: String,
    pub ready: bool,
    pub min_real_rows: usize,
    pub min_families: usize,
    pub min_synthetic_rows: usize,
    pub current_real_rows: usize,
    pub current_families: usize,
    #[serde(default)]
    pub reasons: Vec<String>,
}
