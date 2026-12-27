//! Offline Biscuit-v3-style Ed25519 chained-block attenuation tokens and Datalog
//! monotonicity verifier (Barrier 1 for `narrowing_only` domain modules).
//!
//! Uses `ring::signature` (`Ed25519`) directly because `biscuit-auth` is not vendored
//! in the offline Cargo cache. Cryptographic guarantees match chained ephemeral key
//! attenuation: blocks `>= 1` can only narrow scope and never inject `right(...)` facts.

mod authorizer;
mod redact;
mod token;

pub use authorizer::{BiscuitAuthorizer, PgSessionScope};
pub use redact::redact_biscuit_tokens;
pub use token::{
    AttenuationBlock, AttenuationCheck, BiscuitAuthorityClaims, BiscuitKeyPair, BiscuitToken,
    MAX_ATTENUATION_BLOCKS, MAX_BISCUIT_TTL_SECS, MAX_WIRE_BYTES, MIN_BISCUIT_TTL_SECS,
};

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeSet;

    fn base_claims(now: u64) -> BiscuitAuthorityClaims {
        BiscuitAuthorityClaims {
            tenant_id: "tenant_a".into(),
            task_id: "task_1".into(),
            module_family: "sample_domain".into(),
            gate_epoch: 7,
            allowed_revs: BTreeSet::from(["rev_1".into(), "rev_2".into()]),
            rights: BTreeSet::from(["read".into(), "analyze".into()]),
            issued_at: now,
            expires_at: now + 120,
        }
    }

    #[test]
    fn biscuit_mint_attenuate_verify_and_redact() {
        let now = 1_700_000_000;
        let kp = BiscuitKeyPair::generate().unwrap();
        let token = kp.mint(&base_claims(now)).unwrap();
        let narrowed = token
            .attenuate(&AttenuationBlock {
                checks: vec![
                    AttenuationCheck::RestrictRevs(BTreeSet::from(["rev_1".into()])),
                    AttenuationCheck::RestrictOperations(BTreeSet::from(["analyze".into()])),
                    AttenuationCheck::RequireTenant("tenant_a".into()),
                    AttenuationCheck::RequireMaxEpoch(7),
                ],
                injected_facts: vec![],
            })
            .unwrap();
        let sealed = narrowed.seal_readonly().unwrap();

        assert!(
            BiscuitAuthorizer::authorize(
                &narrowed,
                &kp.public_key_bytes(),
                "tenant_a",
                "task_1",
                7,
                "analyze",
                now + 30,
            )
            .is_err()
        );

        let scope = BiscuitAuthorizer::authorize(
            &sealed,
            &kp.public_key_bytes(),
            "tenant_a",
            "task_1",
            7,
            "analyze",
            now + 30,
        )
        .unwrap();
        assert_eq!(scope.allowed_revs(), &BTreeSet::from(["rev_1".into()]));

        for (tenant, epoch, right, ts) in [
            ("tenant_a", 7, "read", now + 30),
            ("tenant_b", 7, "analyze", now + 30),
            ("tenant_a", 8, "analyze", now + 30),
            ("tenant_a", 7, "analyze", now + 121),
        ] {
            assert!(
                BiscuitAuthorizer::authorize(
                    &sealed,
                    &kp.public_key_bytes(),
                    tenant,
                    "task_1",
                    epoch,
                    right,
                    ts,
                )
                .is_err()
            );
        }

        assert_eq!(format!("{narrowed:?}"), "BiscuitToken([REDACTED])");
        let wire = narrowed.to_wire_string().unwrap();
        let line = format!("req token={wire} status=ok");
        assert!(!redact_biscuit_tokens(&line).contains(&wire[6..]));
        assert!(redact_biscuit_tokens(&line).contains("[REDACTED]"));
        let parsed = BiscuitToken::from_wire_string(&wire).unwrap();
        assert!(
            BiscuitAuthorizer::authorize(
                &parsed,
                &kp.public_key_bytes(),
                "tenant_a",
                "task_1",
                7,
                "analyze",
                now + 30,
            )
            .is_ok()
        );
    }

    #[test]
    fn biscuit_rejects_injected_facts_and_bad_ttl_and_tamper() {
        let now = 1_700_000_000;
        let kp = BiscuitKeyPair::generate().unwrap();
        let mut too_long = base_claims(now);
        too_long.expires_at = now + 301;
        assert!(kp.mint(&too_long).is_err());

        let token = kp.mint(&base_claims(now)).unwrap();
        for fact in [
            "right(\"rev_secret\", \"write\")",
            "\tright(\"rev_secret\",\n\"write\")",
            "custom_fact(1)",
        ] {
            let evil = token
                .attenuate(&AttenuationBlock {
                    checks: vec![],
                    injected_facts: vec![fact.into()],
                })
                .unwrap()
                .seal_readonly()
                .unwrap();
            assert!(
                BiscuitAuthorizer::authorize(
                    &evil,
                    &kp.public_key_bytes(),
                    "tenant_a",
                    "task_1",
                    7,
                    "analyze",
                    now + 10,
                )
                .is_err()
            );
        }

        let mut tampered = token.seal_readonly().unwrap();
        tampered.tamper_authority_sig_for_test();
        assert!(
            BiscuitAuthorizer::authorize(
                &tampered,
                &kp.public_key_bytes(),
                "tenant_a",
                "task_1",
                7,
                "analyze",
                now + 10,
            )
            .is_err()
        );
    }

    #[test]
    fn biscuit_blocks_truncation_secret_leak_and_oversized_inputs() {
        let now = 1_700_000_000;
        let kp = BiscuitKeyPair::generate().unwrap();
        let minted = kp.mint(&base_claims(now)).unwrap();

        let raw_json = serde_json::to_string(&minted).unwrap();
        assert!(!raw_json.contains("next_secret_pkcs8"));

        let narrowed = minted
            .attenuate(&AttenuationBlock {
                checks: vec![AttenuationCheck::RestrictOperations(BTreeSet::from([
                    "analyze".into(),
                ]))],
                injected_facts: vec![],
            })
            .unwrap();
        let wire = narrowed.to_wire_string().unwrap();
        let wire_json = String::from_utf8(hex::decode(&wire["bsct1.".len()..]).unwrap()).unwrap();
        assert!(!wire_json.contains("next_secret_pkcs8"));

        let mut truncated = BiscuitToken::from_wire_string(&wire).unwrap();
        truncated.clear_blocks_for_test();
        assert!(
            BiscuitAuthorizer::authorize(
                &truncated,
                &kp.public_key_bytes(),
                "tenant_a",
                "task_1",
                7,
                "read",
                now + 10,
            )
            .is_err()
        );
        let mut stripped_seal = BiscuitToken::from_wire_string(&wire).unwrap();
        stripped_seal.clear_final_seal_for_test();
        assert!(
            BiscuitAuthorizer::authorize(
                &stripped_seal,
                &kp.public_key_bytes(),
                "tenant_a",
                "task_1",
                7,
                "analyze",
                now + 10,
            )
            .is_err()
        );

        let oversized = format!("bsct1.{}", "a".repeat(MAX_WIRE_BYTES));
        assert!(BiscuitToken::from_wire_string(&oversized).is_err());

        let mut chain = kp.mint(&base_claims(now)).unwrap();
        for _ in 0..MAX_ATTENUATION_BLOCKS {
            chain = chain.attenuate(&AttenuationBlock::default()).unwrap();
        }
        assert!(chain.attenuate(&AttenuationBlock::default()).is_err());
        let mut forged_many = chain.seal_readonly().unwrap();
        forged_many.duplicate_first_block_for_test();
        assert!(
            BiscuitAuthorizer::authorize(
                &forged_many,
                &kp.public_key_bytes(),
                "tenant_a",
                "task_1",
                7,
                "analyze",
                now + 10,
            )
            .is_err()
        );

        let mut in_place = kp.mint(&base_claims(now)).unwrap();
        in_place.seal_in_place().unwrap();
        assert!(!in_place.has_ephemeral_secret());
        assert!(in_place.attenuate(&AttenuationBlock::default()).is_err());
        assert!(
            BiscuitAuthorizer::authorize(
                &in_place,
                &kp.public_key_bytes(),
                "tenant_a",
                "task_1",
                7,
                "analyze",
                now + 10,
            )
            .is_ok()
        );
    }
}
