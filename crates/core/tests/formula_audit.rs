//! Tests for the two-tier Decimal256 formula auditor and ShadowFormulaOracle contract.

use serde_json::json;
use std::collections::BTreeMap;
use unidock_core::formula_audit::*;

fn mk_cell(
    cell: &str,
    formula: Option<&str>,
    cached: CellVal,
    row_hidden: bool,
) -> (String, AuditCell) {
    (
        cell.to_owned(),
        AuditCell {
            cell: cell.to_owned(),
            address: json!({"v": 1, "part": "sheet1", "ref": format!("row{}", cell.trim_start_matches(|c: char| c.is_ascii_alphabetic())), "selector": {"cell": cell}}),
            formula: formula.map(str::to_owned),
            cached,
            row_hidden,
        },
    )
}

fn find<'a>(findings: &'a [AuditFinding], cell: &str) -> &'a AuditOutcome {
    &findings
        .iter()
        .find(|f| f.cell == cell)
        .unwrap_or_else(|| panic!("missing finding for {cell}"))
        .outcome
}

#[test]
fn decimal256_exact_arithmetic_and_rounding() {
    let a = Decimal256::parse("0.1").unwrap();
    let b = Decimal256::parse("0.2").unwrap();
    assert_eq!(a.add(&b).unwrap().to_canonical_string(), "0.3");

    let one = Decimal256::from_i64(1);
    let three = Decimal256::from_i64(3);
    let q = one.div(&three).unwrap();
    assert_eq!(q.to_canonical_string().len(), DECIMAL_PREC + 2); // "0." + 256 threes

    assert_eq!(
        Decimal256::parse("-2.5")
            .unwrap()
            .round_half_up(0)
            .unwrap()
            .to_canonical_string(),
        "-3"
    );
    assert_eq!(
        Decimal256::parse("2.31")
            .unwrap()
            .round_up_from_zero(1)
            .unwrap()
            .to_canonical_string(),
        "2.4"
    );
    assert_eq!(
        Decimal256::parse("-2.39")
            .unwrap()
            .round_down_to_zero(1)
            .unwrap()
            .to_canonical_string(),
        "-2.3"
    );
    assert_eq!(
        Decimal256::parse("-2.1")
            .unwrap()
            .floor_int()
            .unwrap()
            .to_canonical_string(),
        "-3"
    );
}

#[test]
fn subtotal_109_vs_9_hidden_rows_and_nested_skip() {
    let cells: BTreeMap<_, _> = [
        mk_cell("A1", None, CellVal::Number(Decimal256::from_i64(10)), false),
        mk_cell("A2", None, CellVal::Number(Decimal256::from_i64(20)), true), // hidden row
        mk_cell(
            "A3",
            Some("SUBTOTAL(9,A1:A2)"),
            CellVal::Number(Decimal256::from_i64(30)),
            false,
        ),
        mk_cell("A4", None, CellVal::Number(Decimal256::from_i64(5)), false),
        // A5 includes nested subtotal A3 -> must skip A3, keep hidden A2 -> 10+20+5 = 35
        mk_cell(
            "A5",
            Some("SUBTOTAL(9,A1:A4)"),
            CellVal::Number(Decimal256::from_i64(35)),
            false,
        ),
        // A6 uses 109 -> skip nested A3 AND skip hidden A2 -> 10+5 = 15
        mk_cell(
            "A6",
            Some("SUBTOTAL(109,A1:A4)"),
            CellVal::Number(Decimal256::from_i64(35)),
            false,
        ),
    ]
    .into_iter()
    .collect();

    let findings = audit_sheet(&cells, None, &OracleConfig::default());
    assert_eq!(
        find(&findings, "A5"),
        &AuditOutcome::Match {
            computed: "35".into()
        }
    );
    assert_eq!(
        find(&findings, "A6"),
        &AuditOutcome::StaleCache {
            computed: "15".into(),
            cached: "35".into(),
        }
    );
}

#[test]
fn stale_cache_four_states_cycles_and_openformula() {
    let cells: BTreeMap<_, _> = [
        mk_cell("A1", None, CellVal::Number(Decimal256::from_i64(0)), false),
        mk_cell("A2", Some("of:=[.A1:.A1]+5"), CellVal::Absent, false),
        mk_cell("A3", Some("A1+0"), CellVal::EmptyString, false),
        mk_cell(
            "A4",
            Some("B4+1"),
            CellVal::Number(Decimal256::from_i64(1)),
            false,
        ),
        mk_cell(
            "B4",
            Some("A4+1"),
            CellVal::Number(Decimal256::from_i64(2)),
            false,
        ),
        mk_cell(
            "C1",
            Some("[1]Ext!A1*2"),
            CellVal::Number(Decimal256::from_i64(10)),
            false,
        ),
        mk_cell("D1", None, CellVal::Gap("corrupt_cell".into()), false),
        mk_cell(
            "D2",
            Some("D1+1"),
            CellVal::Number(Decimal256::from_i64(1)),
            false,
        ),
    ]
    .into_iter()
    .collect();

    let findings = audit_sheet(&cells, None, &OracleConfig::default());
    assert_eq!(
        find(&findings, "A2"),
        &AuditOutcome::MissingCache {
            computed: "5".into()
        }
    );
    assert_eq!(
        find(&findings, "A3"),
        &AuditOutcome::StaleCache {
            computed: "0".into(),
            cached: "".into(),
        }
    );
    assert!(matches!(find(&findings, "A4"), AuditOutcome::Cycle { .. }));
    assert!(matches!(find(&findings, "B4"), AuditOutcome::Cycle { .. }));
    assert_eq!(find(&findings, "C1"), &AuditOutcome::ExternalLinkRefused);
    assert_eq!(
        find(&findings, "D2"),
        &AuditOutcome::GapPropagated {
            reason: "corrupt_cell".into()
        }
    );

    // Cached policy permits external link cache awareness.
    let cached_cfg = OracleConfig {
        external_links: ExternalLinkPolicy::Cached,
        ..OracleConfig::default()
    };
    let f2 = audit_sheet(&cells, None, &cached_cfg);
    assert_eq!(find(&f2, "C1"), &AuditOutcome::ExternalLinkCached);
}

#[test]
fn functions_and_level2_shadow_oracle_tagging() {
    struct MockOracle;
    impl ShadowFormulaOracle for MockOracle {
        fn engine_name(&self) -> &str {
            "mock-oracle"
        }
        fn evaluate(&self, _req: &OracleRequest) -> Result<OracleResponse, OracleError> {
            // Even if an oracle tries to return a different tag, the wrapper enforces ieee754_only.
            Ok(OracleResponse {
                engine: "mock-oracle".into(),
                value_lexeme: "99.5".into(),
                precision_tag: "exact".into(),
            })
        }
    }

    let cells: BTreeMap<_, _> = [
        mk_cell("A1", None, CellVal::Text("k1".into()), false),
        mk_cell("B1", None, CellVal::Number(Decimal256::from_i64(10)), false),
        mk_cell("A2", None, CellVal::Text("k2".into()), false),
        mk_cell("B2", None, CellVal::Number(Decimal256::from_i64(20)), false),
        mk_cell(
            "C1",
            Some(r#"VLOOKUP("k2",A1:B2,2,FALSE)"#),
            CellVal::Number(Decimal256::from_i64(20)),
            false,
        ),
        mk_cell(
            "C2",
            Some(r#"INDEX(B1:B2,MATCH("k1",A1:A2,0))"#),
            CellVal::Number(Decimal256::from_i64(10)),
            false,
        ),
        mk_cell(
            "C3",
            Some(r#"SUMIFS(B1:B2,A1:A2,"k2")"#),
            CellVal::Number(Decimal256::from_i64(20)),
            false,
        ),
        mk_cell(
            "C4",
            Some(r#"XLOOKUP("k2",A1:A2,B1:B2)"#),
            CellVal::Number(Decimal256::from_i64(20)),
            false,
        ),
    ]
    .into_iter()
    .collect();

    let findings = audit_sheet(&cells, Some(&MockOracle), &OracleConfig::default());
    assert_eq!(
        find(&findings, "C1"),
        &AuditOutcome::Match {
            computed: "20".into()
        }
    );
    assert_eq!(
        find(&findings, "C2"),
        &AuditOutcome::Match {
            computed: "10".into()
        }
    );
    assert_eq!(
        find(&findings, "C3"),
        &AuditOutcome::Match {
            computed: "20".into()
        }
    );
    assert_eq!(
        find(&findings, "C4"),
        &AuditOutcome::ShadowOracleResult {
            value: "99.5".into(),
            precision_tag: PRECISION_TAG_IEEE754.into(),
            engine: "mock-oracle".into(),
        }
    );

    let off = audit_sheet(
        &cells,
        Some(&OfflineFormualizerOracle),
        &OracleConfig::default(),
    );
    assert_eq!(
        find(&off, "C4"),
        &AuditOutcome::UnsupportedFunction {
            name: "XLOOKUP".into()
        }
    );
}

#[test]
fn formula_eval_rejects_negative_indices_lookup_dos_concat_bombs_and_propagates_gaps() {
    let mut cells: BTreeMap<_, _> = [
        mk_cell("A1", None, CellVal::Text("k1".into()), false),
        mk_cell("B1", None, CellVal::Number(Decimal256::from_i64(10)), false),
        mk_cell("A2", None, CellVal::Gap("ocr_uncertain".into()), false),
        mk_cell("B2", None, CellVal::Number(Decimal256::from_i64(20)), false),
        mk_cell("A3", None, CellVal::Text("k3".into()), false),
        mk_cell("B3", None, CellVal::Gap("missing_val".into()), false),
        // Negative/zero INDEX & VLOOKUP indices must return error cleanly (no u32 underflow panic).
        mk_cell("C1", Some("INDEX(A1:B2,-1,1)"), CellVal::Absent, false),
        mk_cell(
            "C2",
            Some(r#"VLOOKUP("k1",A1:B2,-1,FALSE)"#),
            CellVal::Absent,
            false,
        ),
        // Oversized VLOOKUP range capped at MAX_LOOKUP_ROWS.
        mk_cell(
            "C3",
            Some(r#"VLOOKUP("k1",A1:B50000,2,FALSE)"#),
            CellVal::Absent,
            false,
        ),
        // Gap propagation in SUMIF, SUMIFS, COUNTA, SUBTOTAL(3), SUBTOTAL(103).
        mk_cell(
            "D1",
            Some(r#"SUMIF(A1:A2,"k1",B1:B2)"#),
            CellVal::Absent,
            false,
        ),
        mk_cell(
            "D2",
            Some(r#"SUMIF(A3:A3,"k3",B3:B3)"#),
            CellVal::Absent,
            false,
        ),
        mk_cell(
            "D3",
            Some(r#"SUMIFS(B1:B2,A1:A2,"k1")"#),
            CellVal::Absent,
            false,
        ),
        mk_cell("D4", Some("COUNTA(A1:A2)"), CellVal::Absent, false),
        mk_cell("D5", Some("SUBTOTAL(3,A1:A2)"), CellVal::Absent, false),
        mk_cell("D6", Some("SUBTOTAL(103,A1:A2)"), CellVal::Absent, false),
        // Decimal power bomb returns #NUM! cleanly instead of panicking or OOM-ing.
        mk_cell("D7", Some("(1e1000)^1000"), CellVal::Absent, false),
    ]
    .into_iter()
    .collect();

    // Exponential string concatenation bomb: E1 = 1024 bytes, E2 = E1&E1, ..., E9 > 64 KiB.
    cells.insert(
        "E1".into(),
        mk_cell("E1", None, CellVal::Text("x".repeat(1024)), false).1,
    );
    for i in 2..=9 {
        let prev = format!("E{}", i - 1);
        let cur = format!("E{i}");
        let f = format!("{prev}&{prev}");
        cells.insert(
            cur.clone(),
            mk_cell(&cur, Some(&f), CellVal::Absent, false).1,
        );
    }

    let findings = audit_sheet(&cells, None, &OracleConfig::default());
    assert_eq!(
        find(&findings, "C1"),
        &AuditOutcome::MissingCache {
            computed: "#VALUE!".into()
        }
    );
    assert_eq!(
        find(&findings, "C2"),
        &AuditOutcome::MissingCache {
            computed: "#VALUE!".into()
        }
    );
    assert_eq!(
        find(&findings, "C3"),
        &AuditOutcome::MissingCache {
            computed: "#LIMIT!".into()
        }
    );
    assert_eq!(
        find(&findings, "D1"),
        &AuditOutcome::GapPropagated {
            reason: "ocr_uncertain".into()
        }
    );
    assert_eq!(
        find(&findings, "D2"),
        &AuditOutcome::GapPropagated {
            reason: "missing_val".into()
        }
    );
    assert_eq!(
        find(&findings, "D3"),
        &AuditOutcome::GapPropagated {
            reason: "ocr_uncertain".into()
        }
    );
    assert_eq!(
        find(&findings, "D4"),
        &AuditOutcome::GapPropagated {
            reason: "ocr_uncertain".into()
        }
    );
    assert_eq!(
        find(&findings, "D5"),
        &AuditOutcome::GapPropagated {
            reason: "ocr_uncertain".into()
        }
    );
    assert_eq!(
        find(&findings, "D6"),
        &AuditOutcome::GapPropagated {
            reason: "ocr_uncertain".into()
        }
    );
    assert_eq!(
        find(&findings, "D7"),
        &AuditOutcome::MissingCache {
            computed: "#NUM!".into()
        }
    );
    assert_eq!(
        find(&findings, "E9"),
        &AuditOutcome::MissingCache {
            computed: "#LIMIT!".into()
        }
    );
}
