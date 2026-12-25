use super::*;
use serde_json::json;

fn sample_addr() -> Value {
    json!({
        "v": 1,
        "space": "00000000-0000-0000-0000-000000000001",
        "rev": "rev1",
        "snap": "snap1",
        "part": "sheet1",
        "ref": "row1",
        "selector": {"cell": "C1"}
    })
}

fn base_candidate(id: &str, layer: ProjectionLayer, conf: u16, dec: &str) -> OverlayCandidate {
    OverlayCandidate {
        overlay_id: id.to_owned(),
        layer,
        layer_flags: vec![],
        value_state: ValueState::Present,
        raw_text: Some(dec.to_owned()),
        canonical_decimal: Some(dec.to_owned()),
        calibrated_conf_bps: conf,
        resolution_status: ResolutionStatus::Resolved,
        author_error_flag: false,
        reporter: "alice".to_owned(),
        reviewer: None,
        method: "a".repeat(64),
        supersedes_overlay_id: None,
    }
}

#[test]
fn enforces_rank_hierarchy_degraded_native_tiebreak_and_revocation() {
    let mut degraded_native = base_candidate(
        "01900000-0000-7000-8000-000000000001",
        ProjectionLayer::NativeText,
        9900,
        "10.00",
    );
    degraded_native
        .layer_flags
        .push("corrupted_cmap".to_owned());
    let ocr = base_candidate(
        "01900000-0000-7000-8000-000000000002",
        ProjectionLayer::OcrPaddle,
        8000,
        "11.00",
    );
    let clean_native = base_candidate(
        "01900000-0000-7000-8000-000000000003",
        ProjectionLayer::NativeText,
        5000,
        "12.00",
    );
    let vlm1 = base_candidate(
        "01900000-0000-7000-8000-000000000004",
        ProjectionLayer::VlmLocal,
        9000,
        "13.00",
    );
    let vlm2 = base_candidate(
        "01900000-0000-7000-8000-000000000005",
        ProjectionLayer::VlmExternal,
        9000,
        "14.00",
    );
    let mut revoke_vlm2 = base_candidate(
        "01900000-0000-7000-8000-000000000006",
        ProjectionLayer::Revoked,
        0,
        "0",
    );
    revoke_vlm2.value_state = ValueState::Gap;
    revoke_vlm2.raw_text = None;
    revoke_vlm2.canonical_decimal = None;
    revoke_vlm2.resolution_status = ResolutionStatus::Gap;
    revoke_vlm2.supersedes_overlay_id = Some(vlm2.overlay_id.clone());

    assert_eq!(degraded_native.effective_rank(), 10);
    assert_eq!(ocr.effective_rank(), 30);
    assert_eq!(clean_native.effective_rank(), 40);

    let proj = resolve_active_projection(
        sample_addr(),
        &[
            degraded_native.clone(),
            ocr,
            clean_native,
            vlm1.clone(),
            vlm2,
            revoke_vlm2,
        ],
    )
    .unwrap();
    assert_eq!(proj.winning_overlay_id, vlm1.overlay_id);
    assert_eq!(proj.layer_rank, 50);
    assert_eq!(proj.canonical_decimal.as_deref(), Some("13.00"));
    assert!(!proj.author_error_flag);
}

#[test]
fn critic_disputes_without_mutating_and_human_confirms_author_error() {
    let ocr = base_candidate(
        "01900000-0000-7000-8000-000000000010",
        ProjectionLayer::OcrTesseract,
        9100,
        "100.00",
    );
    let mut critic = base_candidate(
        "01900000-0000-7000-8000-000000000011",
        ProjectionLayer::DecimalCritic,
        10000,
        "999.99",
    );
    critic.resolution_status = ResolutionStatus::DisputedArithmetic;

    let disputed =
        resolve_active_projection(sample_addr(), &[ocr.clone(), critic.clone()]).unwrap();
    assert_eq!(disputed.status, ResolutionStatus::DisputedArithmetic);
    assert_eq!(disputed.canonical_decimal.as_deref(), Some("100.00"));
    assert!(!disputed.author_error_flag);

    // Forged author_error_flag on non-human layer fails closed.
    let mut forged = ocr.clone();
    forged.author_error_flag = true;
    forged.resolution_status = ResolutionStatus::ConfirmedAuthorError;
    assert!(resolve_active_projection(sample_addr(), &[forged]).is_err());

    // Self-reviewed human_verified fails closed.
    let mut self_rev = base_candidate(
        "01900000-0000-7000-8000-000000000012",
        ProjectionLayer::HumanVerified,
        10000,
        "100.00",
    );
    self_rev.reviewer = Some("alice".to_owned());
    self_rev.author_error_flag = true;
    self_rev.resolution_status = ResolutionStatus::ConfirmedAuthorError;
    assert!(resolve_active_projection(sample_addr(), &[self_rev]).is_err());

    // Dual-party human_verified wins and confirms author error.
    let mut human = base_candidate(
        "01900000-0000-7000-8000-000000000013",
        ProjectionLayer::HumanVerified,
        10000,
        "100.00",
    );
    human.reviewer = Some("bob".to_owned());
    human.author_error_flag = true;
    human.resolution_status = ResolutionStatus::ConfirmedAuthorError;
    let confirmed = resolve_active_projection(sample_addr(), &[ocr, critic, human]).unwrap();
    assert_eq!(confirmed.status, ResolutionStatus::ConfirmedAuthorError);
    assert!(confirmed.author_error_flag);
    assert_eq!(confirmed.layer_rank, 60);
}

#[test]
fn distinguishes_zero_empty_absent_and_gap() {
    let mut zero = base_candidate(
        "01900000-0000-7000-8000-000000000020",
        ProjectionLayer::OcrTesseract,
        5000,
        "0",
    );
    zero.value_state = ValueState::Zero;
    zero.raw_text = Some("0".to_owned());

    let mut empty = base_candidate(
        "01900000-0000-7000-8000-000000000021",
        ProjectionLayer::VlmLocal,
        5000,
        "0",
    );
    empty.value_state = ValueState::Empty;
    empty.raw_text = Some(String::new());
    empty.canonical_decimal = None;

    let mut gap = base_candidate(
        "01900000-0000-7000-8000-000000000022",
        ProjectionLayer::HumanVerified,
        10000,
        "0",
    );
    gap.value_state = ValueState::Gap;
    gap.raw_text = None;
    gap.canonical_decimal = None;
    gap.resolution_status = ResolutionStatus::Gap;
    gap.reviewer = Some("bob".to_owned());

    // Non-gap wins over gap regardless of layer rank.
    let proj = resolve_active_projection(sample_addr(), &[zero, empty, gap]).unwrap();
    assert_eq!(proj.value_state, ValueState::Empty);
    assert_eq!(proj.winning_layer, ProjectionLayer::VlmLocal);
}
