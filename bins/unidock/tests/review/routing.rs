use crate::helpers::*;
use crate::support::*;
use anyhow::Result;
use serde_json::{Value, json};
use sqlx::query;
use unidock_core::local::*;
use unidock_model::*;
use unidock_pg::{connect, local, review::*};

pub(crate) async fn cpu_route_and_specialist() -> Result<()> {
    use unidock_core::routing::{Budget, Placement, Policy, Route};
    let mut l = Lab::new(false).await?;
    let (_, mut plan, g) = snapshot(&mut l, "policy").await?;
    let usage = unidock_pg::storage::usage(&mut l.db).await?;
    let layers = usage["layers"].as_array().unwrap();
    // New png1 payloads are stored out-of-line in lib_ir_raster_ref + lib_blob;
    // lib_block retains only a lightweight (<512 B) inline json1 blob_ref descriptor.
    assert_eq!(
        l.count("SELECT count(*) FROM lib_block WHERE codec='png1'")
            .await?,
        0
    );
    assert_eq!(
        l.count("SELECT count(*) FROM fs.lib_ir_raster_ref WHERE media_type='image/png'")
            .await?,
        2
    );
    assert!(
        layers
            .iter()
            .any(|r| r["layer"] == "poppler" && r["codec"] == "json1" && r["blocks"] == 2)
    );
    assert!(
        layers
            .iter()
            .any(|r| r["layer"] == "transform" && r["codec"] == "json1" && r["blocks"] == 2)
    );
    let window = &mut plan.windows[0];
    window.targets.push(window.context.remove(1));
    let digit = &window.targets[0];
    let region = digit.region();
    let policy = Policy {
        operations: [("read".into(), "missing".into())].into(),
        documents: [(("read".into(), digit.address.rev.clone()), "ink".into())].into(),
        regions: [(("read".into(), region.clone()), "small".into())].into(),
    };
    let route = |method: &str, profile| Route {
        method: method.into(),
        operation: "read".into(),
        profile,
        placement: Placement::Here,
        memory_mib: 64,
        cpu_ms: 10,
        gpu: false,
        cost_usd8: Some(0),
        admitted: true,
    };
    let mut catalog = [
        route("ink", Profile::Ink),
        route("small", Profile::Transcription),
    ];
    let mut budget = Budget {
        memory_mib: 128,
        cpu_ms: 20,
        ..Default::default()
    };
    for (placement, error) in [
        (Placement::Worker, "remote_denied"),
        (Placement::Provider, "provider_denied"),
    ] {
        catalog[1].placement = placement;
        assert_eq!(
            policy.choose(&catalog, "read", digit, &mut budget).err(),
            Some(error)
        );
    }
    catalog[1].placement = Placement::Here;
    catalog[1].gpu = true;
    assert_eq!(
        policy.choose(&catalog, "read", digit, &mut budget).err(),
        Some("limit")
    );
    catalog[1].gpu = false;
    let decisions = policy.local_plan(&mut plan, &catalog, &mut budget);
    assert_eq!(decisions[&region].as_deref(), Ok("small"));
    assert_eq!(budget.cpu_ms, 0);
    let handler = Hybrid {
        specialist: &Reader("second"),
    };
    local::register(&mut l.db, &handler).await?;
    let run = library!(l)
        .analyze(&mut l.db, "hybrid", &plan, &handler, &g)
        .await?;
    let result = library!(l).outcome(&mut l.db, &run, &g).await?;
    let rows = &result["windows"][0]["outcomes"];
    assert_eq!(rows[0]["proposal"]["spelling"], "0,8");
    assert!(rows[1]["proposal"]["ink_pixels"].as_u64().unwrap() > 0);
    Ok(())
}

pub(crate) async fn stale_computation_and_new_analysis() -> Result<()> {
    struct LoseContext(std::path::PathBuf);
    impl LocalHandler for LoseContext {
        fn manifest(&self) -> Value {
            Reader("lose_context").manifest()
        }
        fn execute(&self, packet: &Packet) -> Result<Vec<Answer>> {
            std::fs::write(&self.0, "p492-poppler\n")?;
            Reader("second").execute(packet)
        }
    }
    let mut l = Lab::new(false).await?;
    let (snap, q, g) = snapshot(&mut l, "analysis").await?;
    let handler = LoseContext(l.gate.0.join("restricted"));
    local::register(&mut l.db, &handler).await?;
    assert!(
        library!(l)
            .analyze(&mut l.db, "lost", &q, &handler, &g)
            .await
            .is_err()
    );
    assert_eq!(l.count("SELECT count(*) FROM wrk_run").await?, 0);
    std::fs::write(&handler.0, "")?;
    let mut admin = connect(&l.socket, &l.fs, "postgres").await?;
    query("INSERT INTO rev_reviewer VALUES('lab','human')")
        .execute(&mut admin)
        .await?;
    for name in ["first", "second"] {
        local::register(&mut l.db, &Reader(name)).await?;
    }
    let old = library!(l)
        .analyze(&mut l.db, "old", &q, &Reader("first"), &g)
        .await?;
    let issue = actor!(l, "operator")
        .report(&mut l.db, &feedback(&old, "finding", "analysis", "0,8"), &g)
        .await?;
    let ids = std::slice::from_ref(&issue);
    decide(&mut l, ids, &snap, None, "checking", &g).await?;
    assert!(decide(&mut l, ids, &snap, None, "fixed", &g).await.is_err());
    let corrected = library!(l)
        .analyze(&mut l.db, "recheck", &q, &Reader("second"), &g)
        .await?;
    let new = library!(l).outcome(&mut l.db, &corrected, &g).await?;
    let evidence = json!({&issue: hex::encode(digest(&new["scope"]))});
    actor!(l, "human")
        .decide(
            &mut l.db,
            Decision {
                command: "verified",
                issues: ids,
                expected_head: &snap,
                replacement: None,
                action: "fixed",
                evidence: &evidence,
            },
            &g,
        )
        .await?;
    assert!(library!(l).outcome(&mut l.db, &old, &g).await.is_err());
    assert_eq!(library!(l).outcome(&mut l.db, &corrected, &g).await?, new);
    assert_eq!(
        l.count("SELECT count(*) FROM wrk_event WHERE kind='head.promoted'")
            .await?,
        1
    );
    Ok(())
}
