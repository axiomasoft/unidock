mod support;

use anyhow::Result;
use fasynthes_model::*;
use fasynthes_pg::extensions::{
    ExtensionSpec, evaluate_narrowing, register_extension, rollback_policy,
};
use fasynthes_pg::seed::{seed_extensions, seed_policy_version};
use serde_json::json;
use sqlx::{query, query_scalar};
use support::*;

#[tokio::test]
async fn d12_extension_registration_and_policy_rollback_bumps_epoch() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let initial_epoch: i64 = query_scalar("SELECT epoch FROM lib_gate")
        .fetch_one(&mut lab.db)
        .await?;
    let initial_pol: Vec<u8> = query_scalar("SELECT policy_sha::bytea FROM lib_gate")
        .fetch_one(&mut lab.db)
        .await?;

    // Seed neutral D12 extensions idempotently via fasynthes_pg::seed.
    let specs = vec![
        ExtensionSpec {
            family: "alpha_domain".into(),
            version: "1".into(),
            kind: "domain_module".into(),
            rules_version: "rules_v1".into(),
            result_schema: "alpha_result_v1".into(),
            manifest: json!({"domain": "alpha", "narrowing_only": true}),
        },
        ExtensionSpec {
            family: "beta_domain".into(),
            version: "1".into(),
            kind: "domain_module".into(),
            rules_version: "rules_v1".into(),
            result_schema: "beta_result_v1".into(),
            manifest: json!({"domain": "beta", "narrowing_only": true}),
        },
    ];
    let seeded = seed_extensions(&mut lab.db, initial_epoch, &specs, "operator").await?;
    let seeded_again = seed_extensions(&mut lab.db, initial_epoch, &specs, "operator").await?;
    assert_eq!(seeded.len(), 2);
    assert_eq!(seeded, seeded_again);

    let spec = &specs[0];
    assert_eq!(
        register_extension(&mut lab.db, initial_epoch, spec, "operator").await?,
        seeded[0]
    );

    // Narrowing-only check fails closed on any deny or error.
    assert!(evaluate_narrowing(true, &[Ok(true)]));
    assert!(!evaluate_narrowing(true, &[Ok(true), Ok(false)]));
    assert!(!evaluate_narrowing(
        true,
        &[Ok(true), Err(anyhow::anyhow!("ext_conflict"))]
    ));

    // Seed a prior policy version and roll back to it -> epoch MUST strictly advance.
    let mut admin = fasynthes_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let prev_sha = seed_policy_version(&mut admin, &json!({"mode": "prev_keep"}), "admin").await?;

    let rollback_proof = sha(b"rollback-proof-1");
    let next_epoch = rollback_policy(
        &mut lab.db,
        initial_epoch,
        &prev_sha,
        "operator",
        "w_rb_1",
        "regression_detected",
        &rollback_proof,
    )
    .await?;
    assert_eq!(next_epoch, initial_epoch + 1);

    // Stale epoch is rejected by guard().
    assert!(
        query("SELECT guard($1)")
            .bind(initial_epoch)
            .execute(&mut lab.db)
            .await
            .is_err()
    );
    query("SELECT guard($1)")
        .bind(next_epoch)
        .execute(&mut lab.db)
        .await?;

    // Policy history is append-only and records the transition.
    let row: (String, Vec<u8>, Vec<u8>, i64, i64) = sqlx::query_as(
        "SELECT action, from_policy::bytea, to_policy::bytea, from_epoch, to_epoch
         FROM pol_history ORDER BY id DESC LIMIT 1",
    )
    .fetch_one(&mut lab.db)
    .await?;
    assert_eq!(row.0, "rollback");
    assert_eq!(row.1, initial_pol);
    assert_eq!(row.2, prev_sha);
    assert_eq!(row.3, initial_epoch);
    assert_eq!(row.4, next_epoch);
    assert!(
        query("DELETE FROM pol_history")
            .execute(&mut admin)
            .await
            .is_err()
    );
    Ok(())
}
