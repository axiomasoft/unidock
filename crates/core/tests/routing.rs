use fasynthes_core::{
    local::{Input, LocalHandler, Packet, Plan, Profile, Technical},
    routing::{Budget, Placement, Policy, Route},
};
use serde_json::json;

fn input() -> Input {
    serde_json::from_value(json!({
        "item":"value",
        "address":{"v":1,"space":"local","rev":"document","snap":"snapshot",
                   "part":"table","ref":"row1","selector":{"cell":"A1"}}
    }))
    .unwrap()
}

fn plan() -> Plan {
    serde_json::from_value(json!({
        "windows":[{"targets":[input()],"context":[],"prior":[]}],
        "default":"unavailable",
        "rules":{"formula":"review","grid":"decimal","text":"spelling","pixels":"ink","missing":"review"}
    })).unwrap()
}

#[test]
fn observed_values_drive_selection_without_coercing_absent_cells() {
    let rules = plan();
    let i = input();
    for (value, profile, why) in [
        (
            json!({"layer":"grid","state":"present","lexeme":"0"}),
            Profile::Decimal,
            "grid",
        ),
        (
            json!({"layer":"text","state":"present","lexeme":"001"}),
            Profile::Spelling,
            "text",
        ),
        (
            json!({"state":"pixels","rgb":"ffffff"}),
            Profile::Ink,
            "pixels",
        ),
        (
            json!({"state":"unknown","cell":{"formula":{"source":"A2"}}}),
            Profile::Review,
            "missing",
        ),
        (
            json!({"layer":"grid","state":"present","lexeme":"1","cell":{"formula":{"source":"A2"}}}),
            Profile::Review,
            "formula",
        ),
    ] {
        assert_eq!(rules.route(&i, &value), (profile, why));
    }
    let packet = Packet {
        targets: [(
            i.item,
            (Profile::Review, json!({"state":"present","lexeme":"1"})),
        )]
        .into(),
        context: Default::default(),
    };
    let answer = Technical.execute(&packet).unwrap();
    assert_eq!(answer[0].gap.as_deref(), Some("review_required"));
    assert!(answer[0].proposal.is_none());
}

#[test]
fn explicit_overrides_win_and_unknown_rules_fail() {
    let i = input();
    let mut p = plan();
    p.documents.insert(i.address.rev.clone(), Profile::Spelling);
    assert_eq!(p.route(&i, &json!({})), (Profile::Spelling, "revision"));
    p.regions.insert(i.region(), Profile::Unavailable);
    assert_eq!(p.route(&i, &json!({})), (Profile::Unavailable, "region"));
    let mut raw = json!(p);
    raw["rules"]["allow_provider"] = json!(true);
    assert!(serde_json::from_value::<Plan>(raw).is_err());
}

#[test]
fn preparing_local_work_cannot_spend_a_remote_budget() {
    let i = input();
    let mut p = plan();
    let policy = Policy {
        operations: [("read".into(), "specialist".into())].into(),
        documents: Default::default(),
        regions: Default::default(),
    };
    let mut budget = Budget {
        memory_mib: 64,
        cpu_ms: 20,
        spend_usd8: 8,
        provider_grant: true,
        ..Default::default()
    };
    let catalog = [Route {
        method: "specialist".into(),
        operation: "read".into(),
        profile: Profile::Transcription,
        placement: Placement::Provider,
        memory_mib: 64,
        cpu_ms: 20,
        gpu: false,
        cost_usd8: Some(8),
        admitted: true,
    }];
    let decisions = policy.local_plan(&mut p, &catalog, &mut budget);
    assert_eq!(decisions[&i.region()], Err("separate_job"));
    assert_eq!(p.regions[&i.region()], Profile::Unavailable);
    assert_eq!((budget.cpu_ms, budget.spend_usd8), (20, 8));
    policy.choose(&catalog, "read", &i, &mut budget).unwrap();
    assert_eq!((budget.cpu_ms, budget.spend_usd8), (0, 0));
}
