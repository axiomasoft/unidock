//! Serde data model for `math-graph/1` and `math-audit/1` payloads.

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::interval::RatInterval;
use crate::rational::ExactRat;
use crate::rounding::{RoundingMode, SumPolicy};

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct RoundingSpec {
    pub mode: RoundingMode,
    pub decimals: u32,
    pub sum_policy: SumPolicy,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NodeState {
    Present,
    Zero,
    Empty,
    Absent,
    Gap,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CandidateValue {
    pub value: String,
    pub nll: String,
    pub source: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct MathNode {
    pub node_id: String,
    pub address: Value,
    pub state: NodeState,
    pub observed_value: Option<String>,
    pub raw_lexeme: Option<String>,
    pub decimals: u32,
    pub rounding_mode: RoundingMode,
    pub upper_bound: Option<String>,
    pub allow_negative: bool,
    pub row_index: Option<i64>,
    pub page: Option<u32>,
    pub role: String,
    pub candidates: Vec<CandidateValue>,
    pub l3_probe_cost: String,
    pub requires_audit: bool,
}

impl MathNode {
    /// Initialize exact interval domain according to the strict 4-state contract.
    /// Returns `None` for structural skip (`Empty`).
    pub fn initial_domain(&self) -> anyhow::Result<Option<RatInterval>> {
        match self.state {
            NodeState::Empty => Ok(None),
            NodeState::Zero => Ok(Some(RatInterval::point(ExactRat::zero()))),
            NodeState::Present => {
                if let Some(raw) = &self.observed_value {
                    let v = ExactRat::parse_decimal(raw)?;
                    Ok(Some(RatInterval::point(v)))
                } else {
                    Ok(Some(self.unknown_interval()?))
                }
            }
            NodeState::Absent | NodeState::Gap => Ok(Some(self.unknown_interval()?)),
        }
    }

    fn unknown_interval(&self) -> anyhow::Result<RatInterval> {
        let hi = match &self.upper_bound {
            Some(u) => Some(ExactRat::parse_decimal(u)?),
            None => None,
        };
        let lo = if self.allow_negative {
            hi.as_ref().map(|v| -v)
        } else {
            Some(ExactRat::zero())
        };
        let has_upper = hi.is_some();
        Ok(RatInterval {
            lo,
            hi,
            lo_inc: lo_bound_inc(self.allow_negative, has_upper),
            hi_inc: has_upper,
        })
    }
}

#[inline]
fn lo_bound_inc(allow_negative: bool, has_upper: bool) -> bool {
    if allow_negative { has_upper } else { true }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FactorKind {
    ProdRound,
    DualProdRound,
    Sum,
    RatioRound,
    LinearExact,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct RatioSpec {
    pub num: i128,
    pub den: i128,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct RatioEntry {
    pub catalog_id: String,
    pub num: i128,
    pub den: i128,
    pub kind: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct MathFactor {
    pub factor_id: String,
    pub kind: FactorKind,
    pub inputs: Vec<String>,
    #[serde(default)]
    pub signs: Vec<i8>,
    pub output: String,
    #[serde(default)]
    pub const_factors: Vec<String>,
    #[serde(default)]
    pub ratio: Option<RatioSpec>,
    #[serde(default)]
    pub addon_node: Option<String>,
    pub decimals: u32,
    pub rounding_mode: RoundingMode,
    pub sum_policy: SumPolicy,
    #[serde(default)]
    pub scale_unit: Option<u64>,
    #[serde(default)]
    pub author_defect_prior: Option<String>,
    pub addresses: Vec<Value>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SequenceGroup {
    pub group_id: String,
    pub ordinals: Vec<i64>,
    pub total_node: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct PageSubtotal {
    pub page: u32,
    pub node_id: String,
    pub value: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ColumnRoleHypothesis {
    pub hypothesis_id: String,
    pub label: String,
    pub factors: Vec<MathFactor>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct MathGraph {
    pub v: u32,
    pub schema: String,
    pub graph_id: String,
    pub scale_unit: u64,
    pub default_rounding: RoundingSpec,
    pub author_defect_prior: String,
    #[serde(default)]
    pub oov_nll_prior: Option<String>,
    pub nodes: Vec<MathNode>,
    pub factors: Vec<MathFactor>,
    #[serde(default)]
    pub ratio_catalog: Vec<RatioEntry>,
    #[serde(default)]
    pub sequence_groups: Vec<SequenceGroup>,
    #[serde(default)]
    pub page_subtotals: Vec<PageSubtotal>,
    #[serde(default)]
    pub column_role_hypotheses: Vec<ColumnRoleHypothesis>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct PrefilterAnomaly {
    pub code: String,
    pub kind: String,
    pub factor_ids: Vec<String>,
    pub node_ids: Vec<String>,
    pub addresses: Vec<Value>,
    pub delta: Option<String>,
    pub detail: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ComponentStatus {
    Consistent,
    RoundingPolicyGap,
    ActiveInconsistent,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ComponentResult {
    pub component_id: String,
    pub status: ComponentStatus,
    pub node_ids: Vec<String>,
    pub factor_ids: Vec<String>,
    pub mus_factors: Vec<String>,
}
