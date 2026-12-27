mod support;

use anyhow::Result;
use serde_json::json;
use sqlx::{query, query_scalar};
use support::*;
use unidock_model::*;
use unidock_pg::extensions::{
    ExtensionSpec, evaluate_narrowing, register_extension, rollback_policy,
};
use unidock_pg::seed::{seed_extensions, seed_policy_version};

#[tokio::test]
async fn d12_extension_registration_and_policy_rollback_bumps_epoch() -> Result<()> {
    let mut lab = Lab::new(false).await?;
    let initial_epoch: i64 = query_scalar("SELECT epoch FROM lib_gate")
        .fetch_one(&mut lab.db)
        .await?;
    let initial_pol: Vec<u8> = query_scalar("SELECT policy_sha::bytea FROM lib_gate")
        .fetch_one(&mut lab.db)
        .await?;

    // Seed neutral D12 extensions idempotently via unidock_pg::seed.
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
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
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

#[tokio::test]
async fn biscuit_rls_scope_and_derived_lineage_cascade() -> Result<()> {
    use std::collections::BTreeSet;
    use unidock_pg::extensions::{
        ProvEdge, apply_biscuit_rls_scope, persist_derived_artifact, query_valid_artifacts,
    };

    let mut lab = Lab::new(false).await?;
    let epoch: i64 = query_scalar("SELECT epoch FROM lib_gate")
        .fetch_one(&mut lab.db)
        .await?;

    // Seed two documents/revisions directly as postgres/admin.
    let mut admin = unidock_pg::connect(&lab.socket, &lab.fs, "postgres").await?;
    let rev_a = "rev_lin_a";
    let rev_b = "rev_lin_b";
    let sha_a = sha(b"lin-blob-a");
    let sha_b = sha(b"lin-blob-b");
    for (doc, rev, digest) in [("doc_lin_a", rev_a, &sha_a), ("doc_lin_b", rev_b, &sha_b)] {
        query("INSERT INTO fs.lib_blob(sha, bytes) VALUES ($1, 16) ON CONFLICT DO NOTHING")
            .bind(digest)
            .execute(&mut admin)
            .await?;
        query("INSERT INTO fs.lib_document(doc) VALUES ($1) ON CONFLICT DO NOTHING")
            .bind(doc)
            .execute(&mut admin)
            .await?;
        query(
            "INSERT INTO fs.lib_revision(rev, doc, version_no, depth, acl, sha, availability, retain_to)
             VALUES ($1, $2, 1, 0, 'open', $3, 'held', clock_timestamp() + interval '1 day')",
        )
        .bind(rev)
        .bind(doc)
        .bind(digest)
        .execute(&mut admin)
        .await?;
    }

    let kp = unidock_core::extensions::BiscuitKeyPair::generate()?;
    let now = 1_700_000_000;
    let tok = kp
        .mint(&unidock_core::extensions::BiscuitAuthorityClaims {
            tenant_id: "tenant_a".into(),
            task_id: "task_lin_1".into(),
            module_family: "alpha_domain".into(),
            gate_epoch: epoch,
            allowed_revs: BTreeSet::from([rev_a.into(), rev_b.into()]),
            rights: BTreeSet::from(["analyze".into()]),
            issued_at: now,
            expires_at: now + 120,
        })?
        .seal_readonly()?;
    let scope_a = unidock_core::extensions::BiscuitAuthorizer::authorize(
        &tok,
        &kp.public_key_bytes(),
        "tenant_a",
        "task_lin_1",
        epoch,
        "analyze",
        now + 10,
    )?;
    let mut tx = sqlx::Connection::begin(&mut lab.db).await?;
    apply_biscuit_rls_scope(&mut tx, &scope_a).await?;
    let base_a = persist_derived_artifact(
        &mut tx,
        &scope_a,
        "2",
        &sha(b"merkle-a"),
        true,
        &json!({"ok": true}),
        &[ProvEdge {
            source_id: "b1".into(),
            target_id: "e1".into(),
            role: "primary_value".into(),
            address: json!({"part": "p1", "ref": "r1"}),
            source_rev: Some(rev_a.into()),
        }],
        &[],
    )
    .await?;
    let composite = persist_derived_artifact(
        &mut tx,
        &scope_a,
        "2",
        &sha(b"merkle-comp"),
        true,
        &json!({"joined": true}),
        &[ProvEdge {
            source_id: "b2".into(),
            target_id: "e2".into(),
            role: "reconciliation_input".into(),
            address: json!({"part": "p1", "ref": "r2"}),
            source_rev: Some(rev_b.into()),
        }],
        &[&base_a],
    )
    .await?;
    let visible = query_valid_artifacts(&mut tx).await?;
    assert!(visible.contains(&base_a) && visible.contains(&composite));
    tx.commit().await?;

    // Revoking rev_a must cascade and hide both base_a and composite from v_valid_artifacts.
    query("SELECT revoke_path($1, $2, 'operator', 'w_lin_rev', $3)")
        .bind(epoch)
        .bind(rev_a)
        .bind(sha(b"rev-proof"))
        .execute(&mut lab.db)
        .await?;
    let after = query_valid_artifacts(&mut lab.db).await?;
    assert!(!after.contains(&base_a));
    assert!(!after.contains(&composite));
    Ok(())
}
