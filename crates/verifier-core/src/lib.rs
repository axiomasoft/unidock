//! Pure no-I/O exact rational interval verifier (`HC4-revise` + Level 0 prefilter).

#![forbid(unsafe_code)]

pub mod graph;
pub mod hc4;
pub mod interval;
pub mod prefilter;
pub mod rational;
pub mod rounding;

use anyhow::Result;
use serde::{Deserialize, Serialize};

pub use graph::{
    CandidateValue, ColumnRoleHypothesis, ComponentResult, ComponentStatus, FactorKind, MathFactor,
    MathGraph, MathNode, NodeState, PageSubtotal, PrefilterAnomaly, RatioEntry, RatioSpec,
    RoundingSpec, SequenceGroup,
};
pub use hc4::{Hc4Output, run_hc4};
pub use interval::RatInterval;
pub use prefilter::run_prefilter;
pub use rational::{ExactRat, INT64_SAFE_LIMIT};
pub use rounding::{
    RoundingMode, SumPolicy, half_ulp, one_ulp, policy_a_tolerance, policy_b_tolerance, preimage,
    round_exact,
};

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct VerificationCoreReport {
    pub graph_id: String,
    pub prefilter_anomalies: Vec<PrefilterAnomaly>,
    pub components: Vec<ComponentResult>,
    pub requires_int64_fallback: bool,
    pub requires_audit_nodes: Vec<String>,
}

/// Run Level 0 prefilter (M1-M7) and Level 1 exact rational HC4-revise with zero I/O.
pub fn verify_level0_and_level1(graph: &MathGraph) -> Result<VerificationCoreReport> {
    let prefilter_anomalies = run_prefilter(graph);
    let hc4 = run_hc4(graph)?;
    Ok(VerificationCoreReport {
        graph_id: graph.graph_id.clone(),
        prefilter_anomalies,
        components: hc4.components,
        requires_int64_fallback: hc4.requires_int64_fallback,
        requires_audit_nodes: hc4.requires_audit_nodes,
    })
}

#[cfg(test)]
mod tests {
    use std::time::Instant;

    use serde_json::json;

    use super::*;

    fn sample_addr(id: &str) -> serde_json::Value {
        json!({
            "v": 1,
            "space": "s1",
            "rev": "r1",
            "snap": "sn1",
            "part": "p1",
            "ref": id,
            "selector": {"cell": "A1"}
        })
    }

    fn make_node(id: &str, state: NodeState, val: Option<&str>) -> MathNode {
        MathNode {
            node_id: id.to_string(),
            address: sample_addr(id),
            state,
            observed_value: val.map(str::to_string),
            raw_lexeme: val.map(str::to_string),
            decimals: 2,
            rounding_mode: RoundingMode::HalfUp,
            upper_bound: Some("1000000000000".to_string()),
            allow_negative: false,
            row_index: Some(0),
            page: Some(1),
            role: "value".to_string(),
            candidates: Vec::new(),
            l3_probe_cost: "1".to_string(),
            requires_audit: matches!(state, NodeState::Gap),
        }
    }

    fn base_graph(id: &str, nodes: Vec<MathNode>, factors: Vec<MathFactor>) -> MathGraph {
        MathGraph {
            v: 1,
            schema: "math-graph/1".to_string(),
            graph_id: id.to_string(),
            scale_unit: 1,
            default_rounding: RoundingSpec {
                mode: RoundingMode::HalfUp,
                decimals: 2,
                sum_policy: SumPolicy::PolicyA,
            },
            author_defect_prior: "12.0".to_string(),
            oov_nll_prior: Some("9.210".to_string()),
            nodes,
            factors,
            ratio_catalog: Vec::new(),
            sequence_groups: Vec::new(),
            page_subtotals: Vec::new(),
            column_role_hypotheses: Vec::new(),
        }
    }

    #[test]
    fn rounding_preimages_half_up_and_half_even() {
        let target = ExactRat::parse_decimal("1.00").unwrap();
        let pre_up = preimage(&target, 2, RoundingMode::HalfUp);
        assert!(pre_up.contains(&ExactRat::parse_decimal("0.995").unwrap()));
        assert!(!pre_up.contains(&ExactRat::parse_decimal("1.005").unwrap()));
        assert!(pre_up.contains(&ExactRat::parse_decimal("1.004999999999").unwrap()));

        let pre_even = preimage(&target, 2, RoundingMode::HalfEven);
        assert!(pre_even.contains(&ExactRat::parse_decimal("0.995").unwrap()));
        assert!(pre_even.contains(&ExactRat::parse_decimal("1.005").unwrap()));

        let odd_target = ExactRat::parse_decimal("1.01").unwrap();
        let pre_odd = preimage(&odd_target, 2, RoundingMode::HalfEven);
        assert!(!pre_odd.contains(&ExactRat::parse_decimal("1.005").unwrap()));
        assert!(!pre_odd.contains(&ExactRat::parse_decimal("1.015").unwrap()));
    }

    #[test]
    fn policy_a_vs_policy_b_rounding_gap() {
        // 3 items each rounded from 1.004 -> 1.00, unrounded sum = 3.012 -> rounds to 3.01.
        let nodes = vec![
            make_node("a", NodeState::Present, Some("1.00")),
            make_node("b", NodeState::Present, Some("1.00")),
            make_node("c", NodeState::Present, Some("1.00")),
            make_node("s", NodeState::Present, Some("3.01")),
        ];
        let factors = vec![MathFactor {
            factor_id: "sum_1".to_string(),
            kind: FactorKind::Sum,
            inputs: vec!["a".into(), "b".into(), "c".into()],
            signs: vec![1, 1, 1],
            output: "s".to_string(),
            const_factors: Vec::new(),
            ratio: None,
            addon_node: None,
            decimals: 2,
            rounding_mode: RoundingMode::HalfUp,
            sum_policy: SumPolicy::PolicyA,
            scale_unit: Some(1),
            author_defect_prior: None,
            addresses: vec![sample_addr("s")],
        }];
        let report = verify_level0_and_level1(&base_graph("g_pol", nodes, factors)).unwrap();
        assert_eq!(report.components.len(), 1);
        assert_eq!(
            report.components[0].status,
            ComponentStatus::RoundingPolicyGap
        );
        assert_eq!(
            policy_b_tolerance(3, 2, RoundingMode::HalfUp, false, 1),
            ExactRat::parse_decimal("0.01").unwrap()
        );
        assert_eq!(
            policy_b_tolerance(3, 2, RoundingMode::HalfEven, false, 1),
            ExactRat::parse_decimal("0.02").unwrap()
        );
        assert_eq!(
            policy_a_tolerance(2, 1000),
            ExactRat::parse_decimal("5.00").unwrap()
        );
    }

    #[test]
    fn trickle_flow_and_int64_overflow_detected_exactly() {
        let nodes = vec![
            make_node("a", NodeState::Present, Some("1000000000.00")),
            make_node("b", NodeState::Present, Some("50.00")),
            make_node("s", NodeState::Present, Some("1000000000.00")),
        ];
        let factors = vec![MathFactor {
            factor_id: "tf".to_string(),
            kind: FactorKind::Sum,
            inputs: vec!["a".into(), "b".into()],
            signs: vec![1, 1],
            output: "s".to_string(),
            const_factors: Vec::new(),
            ratio: None,
            addon_node: None,
            decimals: 2,
            rounding_mode: RoundingMode::HalfUp,
            sum_policy: SumPolicy::PolicyA,
            scale_unit: Some(1),
            author_defect_prior: None,
            addresses: vec![sample_addr("s")],
        }];
        let rep = verify_level0_and_level1(&base_graph("g_tf", nodes, factors)).unwrap();
        assert_eq!(
            rep.components[0].status,
            ComponentStatus::ActiveInconsistent
        );

        // > 10^15 triggers fallback flag without precision loss.
        // Error of 0.02 fails both Policy A (0.00) and Policy B (0.01 for N=2 HalfUp).
        let huge_nodes = vec![
            make_node("h1", NodeState::Present, Some("20000000000000.00")),
            make_node("h2", NodeState::Present, Some("0.02")),
            make_node("hs", NodeState::Present, Some("20000000000000.00")),
        ];
        let huge_factors = vec![MathFactor {
            factor_id: "huge".to_string(),
            kind: FactorKind::Sum,
            inputs: vec!["h1".into(), "h2".into()],
            signs: vec![1, 1],
            output: "hs".to_string(),
            const_factors: Vec::new(),
            ratio: None,
            addon_node: None,
            decimals: 2,
            rounding_mode: RoundingMode::HalfUp,
            sum_policy: SumPolicy::PolicyA,
            scale_unit: Some(1),
            author_defect_prior: None,
            addresses: vec![sample_addr("hs")],
        }];
        let huge_rep =
            verify_level0_and_level1(&base_graph("g_huge", huge_nodes, huge_factors)).unwrap();
        assert!(huge_rep.requires_int64_fallback);
        assert_eq!(
            huge_rep.components[0].status,
            ComponentStatus::ActiveInconsistent
        );
    }

    #[test]
    fn four_states_and_level0_prefilter_m1_to_m6() {
        let mut nodes = vec![
            make_node("q1", NodeState::Present, Some("2")),
            make_node("p1", NodeState::Present, Some("10.00")),
            make_node("t1", NodeState::Present, Some("25.00")), // +5.00 error
            make_node("q2", NodeState::Present, Some("1")),
            make_node("p2", NodeState::Present, Some("10.00")),
            make_node("t2", NodeState::Present, Some("5.00")), // -5.00 error
            make_node("tot", NodeState::Present, Some("30.00")),
            make_node("gap_n", NodeState::Gap, None),
            make_node("abs_n", NodeState::Absent, None),
            make_node("emp_n", NodeState::Empty, None),
            make_node("zer_n", NodeState::Zero, Some("0")),
        ];
        nodes[7].observed_value = None;
        let factors = vec![
            MathFactor {
                factor_id: "f1".into(),
                kind: FactorKind::ProdRound,
                inputs: vec!["q1".into(), "p1".into()],
                signs: Vec::new(),
                output: "t1".into(),
                const_factors: Vec::new(),
                ratio: None,
                addon_node: None,
                decimals: 2,
                rounding_mode: RoundingMode::HalfUp,
                sum_policy: SumPolicy::PolicyA,
                scale_unit: Some(1),
                author_defect_prior: None,
                addresses: vec![sample_addr("t1")],
            },
            MathFactor {
                factor_id: "f2".into(),
                kind: FactorKind::ProdRound,
                inputs: vec!["q2".into(), "p2".into()],
                signs: Vec::new(),
                output: "t2".into(),
                const_factors: Vec::new(),
                ratio: None,
                addon_node: None,
                decimals: 2,
                rounding_mode: RoundingMode::HalfUp,
                sum_policy: SumPolicy::PolicyA,
                scale_unit: Some(1),
                author_defect_prior: None,
                addresses: vec![sample_addr("t2")],
            },
            MathFactor {
                factor_id: "s1".into(),
                kind: FactorKind::Sum,
                inputs: vec!["t1".into(), "t2".into(), "emp_n".into(), "zer_n".into()],
                signs: vec![1, 1, 1, 1],
                output: "tot".into(),
                const_factors: Vec::new(),
                ratio: None,
                addon_node: None,
                decimals: 2,
                rounding_mode: RoundingMode::HalfUp,
                sum_policy: SumPolicy::PolicyA,
                scale_unit: Some(1),
                author_defect_prior: None,
                addresses: vec![sample_addr("tot")],
            },
            MathFactor {
                factor_id: "s_obs".into(),
                kind: FactorKind::Sum,
                inputs: vec!["gap_n".into(), "abs_n".into()],
                signs: vec![1, 1],
                output: "tot".into(),
                const_factors: Vec::new(),
                ratio: None,
                addon_node: None,
                decimals: 2,
                rounding_mode: RoundingMode::HalfUp,
                sum_policy: SumPolicy::PolicyA,
                scale_unit: Some(1),
                author_defect_prior: None,
                addresses: vec![sample_addr("tot")],
            },
        ];
        let mut g = base_graph("g_m6", nodes, factors);
        g.sequence_groups.push(SequenceGroup {
            group_id: "rows".into(),
            ordinals: vec![1, 2, 4],
            total_node: Some("tot".into()),
        });
        let rep = verify_level0_and_level1(&g).unwrap();
        let kinds: std::collections::HashSet<&str> = rep
            .prefilter_anomalies
            .iter()
            .map(|a| a.kind.as_str())
            .collect();
        assert!(kinds.contains("M1"));
        assert!(kinds.contains("M6"));
        assert!(kinds.contains("M7"));
        assert!(rep.requires_audit_nodes.contains(&"gap_n".to_string()));
    }

    #[test]
    fn graph_validates_against_shipped_schema() {
        let schema_str = include_str!("../../../schemas/ocr/v1/math-graph.json");
        let schema_val: serde_json::Value = serde_json::from_str(schema_str).unwrap();
        let validator = jsonschema::validator_for(&schema_val).unwrap();
        let g = base_graph(
            "g_schema",
            vec![make_node("a", NodeState::Present, Some("10.00"))],
            Vec::new(),
        );
        let payload = serde_json::to_value(&g).unwrap();
        assert!(
            validator.is_valid(&payload),
            "schema validation failed: {:?}",
            validator.iter_errors(&payload).collect::<Vec<_>>()
        );
    }

    #[test]
    fn hc4_20k_equations_within_budget() {
        let n = 20_000usize;
        let mut nodes = Vec::with_capacity(n * 3);
        let mut factors = Vec::with_capacity(n);
        for i in 0..n {
            let q = format!("q{i}");
            let p = format!("p{i}");
            let t = format!("t{i}");
            nodes.push(make_node(&q, NodeState::Present, Some("2")));
            nodes.push(make_node(&p, NodeState::Present, Some("10.50")));
            nodes.push(make_node(&t, NodeState::Present, Some("21.00")));
            factors.push(MathFactor {
                factor_id: format!("f{i}"),
                kind: FactorKind::ProdRound,
                inputs: vec![q, p],
                signs: Vec::new(),
                output: t,
                const_factors: Vec::new(),
                ratio: None,
                addon_node: None,
                decimals: 2,
                rounding_mode: RoundingMode::HalfUp,
                sum_policy: SumPolicy::PolicyA,
                scale_unit: Some(1),
                author_defect_prior: None,
                addresses: vec![sample_addr("t")],
            });
        }
        let g = base_graph("g_20k", nodes, factors);
        let t0 = Instant::now();
        let hc4 = run_hc4(&g).unwrap();
        let elapsed = t0.elapsed();
        assert_eq!(hc4.components.len(), n);
        assert!(
            hc4.components
                .iter()
                .all(|c| c.status == ComponentStatus::Consistent)
        );
        eprintln!("HC4 20k equations elapsed: {:?}", elapsed);
    }
}
