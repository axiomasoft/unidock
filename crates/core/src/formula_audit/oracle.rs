//! Level-2 optional shadow oracle contract (e.g. Formualizer 0.18.0 when available).
//! All outputs from a Level-2 oracle are unconditionally tagged `ieee754_only`.

use serde::{Deserialize, Serialize};

pub const PRECISION_TAG_IEEE754: &str = "ieee754_only";

/// Excel 365 functions routed to Level-2 shadow oracle when not supported in Level-1 Decimal256.
pub const LEVEL2_FUNCTIONS: &[&str] = &[
    "XLOOKUP", "FILTER", "SORT", "LET", "LAMBDA", "NPV", "IRR",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum ExternalLinkPolicy {
    Refuse,
    Cached,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OracleLimits {
    pub max_input_bytes: u64,
    pub max_part_bytes: u64,
    pub max_affected_work: usize,
    pub budget_ms: u64,
}

impl Default for OracleLimits {
    fn default() -> Self {
        Self {
            max_input_bytes: unidock_model::MAX,
            max_part_bytes: unidock_model::EXPANDED,
            max_affected_work: 100_000,
            budget_ms: 5_000,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OracleConfig {
    pub external_links: ExternalLinkPolicy,
    pub clock_epoch_ms: i64,
    pub seed: u64,
    pub limits: OracleLimits,
}

impl Default for OracleConfig {
    fn default() -> Self {
        Self {
            external_links: ExternalLinkPolicy::Refuse,
            clock_epoch_ms: 1_766_620_800_000,
            seed: 42,
            limits: OracleLimits::default(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OracleRequest {
    pub cell: String,
    pub formula: String,
    pub config: OracleConfig,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct OracleResponse {
    pub engine: String,
    pub value_lexeme: String,
    /// Unconditionally forced to `ieee754_only` by the auditor wrapper.
    pub precision_tag: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum OracleError {
    Unavailable(String),
    Refused(String),
    LimitExceeded(String),
}

pub trait ShadowFormulaOracle {
    fn engine_name(&self) -> &str;
    fn evaluate(&self, req: &OracleRequest) -> Result<OracleResponse, OracleError>;
}

/// Offline contract returned when optional `formualizer 0.18.0` crate is not linked.
#[derive(Debug, Default)]
pub struct OfflineFormualizerOracle;

impl ShadowFormulaOracle for OfflineFormualizerOracle {
    fn engine_name(&self) -> &str {
        "formualizer-0.18.0-offline"
    }

    fn evaluate(&self, _req: &OracleRequest) -> Result<OracleResponse, OracleError> {
        Err(OracleError::Unavailable(
            "formualizer 0.18.0 crate is absent in offline build".into(),
        ))
    }
}

pub fn call_oracle_tagged(
    oracle: &dyn ShadowFormulaOracle,
    req: &OracleRequest,
) -> Result<OracleResponse, OracleError> {
    let mut resp = oracle.evaluate(req)?;
    // Never allow an oracle to claim exact Decimal precision.
    resp.precision_tag = PRECISION_TAG_IEEE754.to_owned();
    Ok(resp)
}
