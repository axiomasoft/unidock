//! Deterministic `active-projection/1` multi-layer overlay resolver.
//! Ranks: `human_verified=60` (dual-party), `vlm_local/external=50`, clean `native_text=40`,
//! `ocr_paddle/tesseract=30`, degraded `native_text` (`corrupted_cmap`/`stamp_occlusion`/`hidden`)=10,
//! `revoked/gap=0`. Tie-breaker: `(value_state != gap, layer_rank, calibrated_conf_bps, overlay_id)`.
use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use unidock_model::{Error, is_canonical_decimal};

pub const MAX_CONF_BPS: u16 = 10_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProjectionLayer {
    HumanVerified,
    VlmLocal,
    VlmExternal,
    NativeText,
    OcrPaddle,
    OcrTesseract,
    DecimalCritic,
    Revoked,
}

impl ProjectionLayer {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::HumanVerified => "human_verified",
            Self::VlmLocal => "vlm_local",
            Self::VlmExternal => "vlm_external",
            Self::NativeText => "native_text",
            Self::OcrPaddle => "ocr_paddle",
            Self::OcrTesseract => "ocr_tesseract",
            Self::DecimalCritic => "decimal_critic",
            Self::Revoked => "revoked",
        }
    }

    pub fn parse(raw: &str) -> Result<Self> {
        match raw {
            "human_verified" => Ok(Self::HumanVerified),
            "vlm_local" => Ok(Self::VlmLocal),
            "vlm_external" => Ok(Self::VlmExternal),
            "native_text" => Ok(Self::NativeText),
            "ocr_paddle" => Ok(Self::OcrPaddle),
            "ocr_tesseract" => Ok(Self::OcrTesseract),
            "decimal_critic" => Ok(Self::DecimalCritic),
            "revoked" => Ok(Self::Revoked),
            _ => anyhow::bail!(Error::BadSchema),
        }
    }

    /// Compute deterministic layer rank (`0..=60`).
    pub fn rank(self, flags: &[String]) -> u8 {
        match self {
            Self::HumanVerified => 60,
            Self::VlmLocal | Self::VlmExternal => 50,
            Self::NativeText => {
                let degraded = flags
                    .iter()
                    .any(|f| matches!(f.as_str(), "corrupted_cmap" | "stamp_occlusion" | "hidden"));
                if degraded { 10 } else { 40 }
            }
            Self::OcrPaddle | Self::OcrTesseract => 30,
            Self::DecimalCritic | Self::Revoked => 0,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ValueState {
    Zero,
    Empty,
    Absent,
    Gap,
    Present,
}

impl ValueState {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Zero => "zero",
            Self::Empty => "empty",
            Self::Absent => "absent",
            Self::Gap => "gap",
            Self::Present => "present",
        }
    }

    pub fn parse(raw: &str) -> Result<Self> {
        match raw {
            "zero" => Ok(Self::Zero),
            "empty" => Ok(Self::Empty),
            "absent" => Ok(Self::Absent),
            "gap" => Ok(Self::Gap),
            "present" => Ok(Self::Present),
            _ => anyhow::bail!(Error::BadSchema),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum ResolutionStatus {
    Resolved,
    DisputedArithmetic,
    ConfirmedAuthorError,
    Gap,
}

impl ResolutionStatus {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Resolved => "RESOLVED",
            Self::DisputedArithmetic => "DISPUTED_ARITHMETIC",
            Self::ConfirmedAuthorError => "CONFIRMED_AUTHOR_ERROR",
            Self::Gap => "GAP",
        }
    }

    pub fn parse(raw: &str) -> Result<Self> {
        match raw {
            "RESOLVED" => Ok(Self::Resolved),
            "DISPUTED_ARITHMETIC" => Ok(Self::DisputedArithmetic),
            "CONFIRMED_AUTHOR_ERROR" => Ok(Self::ConfirmedAuthorError),
            "GAP" => Ok(Self::Gap),
            _ => anyhow::bail!(Error::BadSchema),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OverlayCandidate {
    /// UUIDv7 string for monotonic deterministic tie-breaking.
    pub overlay_id: String,
    pub layer: ProjectionLayer,
    #[serde(default)]
    pub layer_flags: Vec<String>,
    pub value_state: ValueState,
    #[serde(default)]
    pub raw_text: Option<String>,
    #[serde(default)]
    pub canonical_decimal: Option<String>,
    pub calibrated_conf_bps: u16,
    pub resolution_status: ResolutionStatus,
    pub author_error_flag: bool,
    pub reporter: String,
    #[serde(default)]
    pub reviewer: Option<String>,
    pub method: String,
    #[serde(default)]
    pub supersedes_overlay_id: Option<String>,
}

impl OverlayCandidate {
    pub fn validate(&self) -> Result<()> {
        ensure!(!self.overlay_id.is_empty(), Error::BadSchema);
        ensure!(self.calibrated_conf_bps <= MAX_CONF_BPS, Error::BadSchema);
        ensure!(!self.reporter.is_empty(), Error::BadSchema);
        ensure!(
            self.method.len() == 64
                && self
                    .method
                    .bytes()
                    .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()),
            Error::BadSchema
        );
        match self.value_state {
            ValueState::Zero => {
                ensure!(
                    self.canonical_decimal.as_deref() == Some("0"),
                    Error::BadSchema
                );
            }
            ValueState::Empty => {
                ensure!(
                    self.raw_text.as_deref() == Some("") && self.canonical_decimal.is_none(),
                    Error::BadSchema
                );
            }
            ValueState::Absent | ValueState::Gap => {
                ensure!(
                    self.raw_text.is_none() && self.canonical_decimal.is_none(),
                    Error::BadSchema
                );
            }
            ValueState::Present => {
                ensure!(
                    self.raw_text.is_some() || self.canonical_decimal.is_some(),
                    Error::BadSchema
                );
            }
        }
        if let Some(dec) = self.canonical_decimal.as_deref() {
            ensure!(is_canonical_decimal(dec), Error::BadSchema);
        }
        if self.layer == ProjectionLayer::HumanVerified {
            ensure!(
                self.reviewer
                    .as_deref()
                    .is_some_and(|rev| !rev.is_empty() && rev != self.reporter),
                Error::Denied
            );
        }
        if self.author_error_flag
            || self.resolution_status == ResolutionStatus::ConfirmedAuthorError
        {
            ensure!(
                self.author_error_flag
                    && self.resolution_status == ResolutionStatus::ConfirmedAuthorError
                    && self.layer == ProjectionLayer::HumanVerified
                    && self
                        .reviewer
                        .as_deref()
                        .is_some_and(|rev| !rev.is_empty() && rev != self.reporter),
                Error::Denied
            );
        }
        if self.value_state == ValueState::Gap {
            ensure!(
                self.resolution_status == ResolutionStatus::Gap,
                Error::BadSchema
            );
        }
        if self.layer == ProjectionLayer::DecimalCritic {
            ensure!(
                matches!(
                    self.resolution_status,
                    ResolutionStatus::Resolved
                        | ResolutionStatus::DisputedArithmetic
                        | ResolutionStatus::Gap
                ),
                Error::Denied
            );
        }
        Ok(())
    }

    pub fn effective_rank(&self) -> u8 {
        if self.value_state == ValueState::Gap {
            0
        } else {
            self.layer.rank(&self.layer_flags)
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OverlayProvenance {
    pub overlay_id: String,
    pub layer: String,
    pub layer_rank: u8,
    pub calibrated_conf_bps: u16,
    pub value_state: String,
    pub resolution_status: String,
    pub reporter: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reviewer: Option<String>,
    pub method: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ActiveProjection {
    pub schema_v: u16,
    pub address: Value,
    pub status: ResolutionStatus,
    pub value_state: ValueState,
    pub author_error_flag: bool,
    pub layer_rank: u8,
    pub calibrated_conf_bps: u16,
    pub winning_layer: ProjectionLayer,
    pub winning_overlay_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub raw_text: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub canonical_decimal: Option<String>,
    pub provenance: Vec<OverlayProvenance>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub ext: BTreeMap<String, Value>,
}

/// Deterministically resolve the active projection for a single `address/1` anchor/selector.
///
/// Rules:
/// - All candidates are validated; forged `author_error_flag` or self-review fails closed.
/// - Any candidate targeted by a `revoked` overlay's `supersedes_overlay_id` is excluded.
/// - `decimal_critic` never mutates values or wins selection; it only escalates `RESOLVED`
///   to `DISPUTED_ARITHMETIC` unless a dual-party `human_verified` overlay resolves it.
/// - Winner is `argmax(value_state != gap, effective_rank, calibrated_conf_bps, overlay_id)`.
pub fn resolve_active_projection(
    address: Value,
    candidates: &[OverlayCandidate],
) -> Result<ActiveProjection> {
    ensure!(!candidates.is_empty(), Error::BadSchema);
    ensure!(address.is_object() && address["v"] == 1, Error::BadSchema);

    let mut revoked_targets = BTreeSet::new();
    for c in candidates {
        c.validate()?;
        if c.layer == ProjectionLayer::Revoked
            && let Some(target) = c.supersedes_overlay_id.as_deref()
        {
            revoked_targets.insert(target);
        }
    }

    let mut provenance = Vec::with_capacity(candidates.len());
    let mut best: Option<&OverlayCandidate> = None;
    let mut best_key: Option<(bool, u8, u16, &str)> = None;
    let mut critic_disputed = false;

    for c in candidates {
        let rank = c.effective_rank();
        provenance.push(OverlayProvenance {
            overlay_id: c.overlay_id.clone(),
            layer: c.layer.as_str().to_owned(),
            layer_rank: rank,
            calibrated_conf_bps: c.calibrated_conf_bps,
            value_state: c.value_state.as_str().to_owned(),
            resolution_status: c.resolution_status.as_str().to_owned(),
            reporter: c.reporter.clone(),
            reviewer: c.reviewer.clone(),
            method: c.method.clone(),
        });
        if c.layer == ProjectionLayer::DecimalCritic {
            if c.resolution_status == ResolutionStatus::DisputedArithmetic
                && !revoked_targets.contains(c.overlay_id.as_str())
            {
                critic_disputed = true;
            }
            continue;
        }
        if c.layer == ProjectionLayer::Revoked || revoked_targets.contains(c.overlay_id.as_str()) {
            continue;
        }
        let key = (
            c.value_state != ValueState::Gap,
            rank,
            c.calibrated_conf_bps,
            c.overlay_id.as_str(),
        );
        if best_key.is_none_or(|cur| key > cur) {
            best_key = Some(key);
            best = Some(c);
        }
    }

    let Some(winner) = best else {
        let fallback = candidates
            .iter()
            .max_by_key(|c| c.overlay_id.as_str())
            .expect("non-empty candidates");
        return Ok(ActiveProjection {
            schema_v: 1,
            address,
            status: ResolutionStatus::Gap,
            value_state: ValueState::Gap,
            author_error_flag: false,
            layer_rank: 0,
            calibrated_conf_bps: 0,
            winning_layer: ProjectionLayer::Revoked,
            winning_overlay_id: fallback.overlay_id.clone(),
            raw_text: None,
            canonical_decimal: None,
            provenance,
            ext: BTreeMap::new(),
        });
    };

    let (status, author_error_flag) = if winner.value_state == ValueState::Gap {
        (ResolutionStatus::Gap, false)
    } else if winner.layer == ProjectionLayer::HumanVerified && winner.author_error_flag {
        (ResolutionStatus::ConfirmedAuthorError, true)
    } else if winner.layer == ProjectionLayer::HumanVerified {
        (ResolutionStatus::Resolved, false)
    } else if critic_disputed {
        (ResolutionStatus::DisputedArithmetic, false)
    } else {
        (winner.resolution_status, false)
    };

    Ok(ActiveProjection {
        schema_v: 1,
        address,
        status,
        value_state: winner.value_state,
        author_error_flag,
        layer_rank: winner.effective_rank(),
        calibrated_conf_bps: winner.calibrated_conf_bps,
        winning_layer: winner.layer,
        winning_overlay_id: winner.overlay_id.clone(),
        raw_text: winner.raw_text.clone(),
        canonical_decimal: winner.canonical_decimal.clone(),
        provenance,
        ext: BTreeMap::new(),
    })
}

#[cfg(test)]
#[path = "active_tests.rs"]
mod tests;
