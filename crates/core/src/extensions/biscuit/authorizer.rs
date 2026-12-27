//! Biscuit signature-chain and monotonic attenuation authorizer.

use super::token::{
    AttenuationBlock, AttenuationCheck, BiscuitAuthorityClaims, BiscuitToken,
    MAX_ATTENUATION_BLOCKS, authority_signing_message, block_signing_message,
    final_seal_signing_message,
};
use anyhow::{Result, anyhow, ensure};
use ring::signature::{ED25519, UnparsedPublicKey};
use serde::Serialize;
use std::collections::BTreeSet;
use unidock_model::Error;

/// Verified session scope derived strictly from a validated Biscuit token (never caller input).
#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct PgSessionScope {
    tenant_id: String,
    task_id: String,
    module_family: String,
    gate_epoch: i64,
    allowed_revs: BTreeSet<String>,
}

impl PgSessionScope {
    pub fn tenant_id(&self) -> &str {
        &self.tenant_id
    }

    pub fn task_id(&self) -> &str {
        &self.task_id
    }

    pub fn module_family(&self) -> &str {
        &self.module_family
    }

    pub fn gate_epoch(&self) -> i64 {
        self.gate_epoch
    }

    pub fn allowed_revs(&self) -> &BTreeSet<String> {
        &self.allowed_revs
    }
}

pub struct BiscuitAuthorizer;

impl BiscuitAuthorizer {
    /// Verifies the Ed25519 signature chain, terminal `final_seal`, monotonic attenuation rules,
    /// TTL window, `task_id`, `tenant_id`, `gate_epoch`, and required operation right.
    pub fn authorize(
        token: &BiscuitToken,
        root_public_key: &[u8],
        expected_tenant: &str,
        expected_task: &str,
        current_gate_epoch: i64,
        required_right: &str,
        now_unix_secs: u64,
    ) -> Result<PgSessionScope> {
        ensure!(token.blocks.len() <= MAX_ATTENUATION_BLOCKS, Error::Limit);
        ensure!(
            !token.final_seal.is_empty() && token.next_secret_pkcs8.is_none(),
            Error::Denied
        );

        let auth_msg =
            authority_signing_message(&token.authority.payload, &token.authority.next_pubkey);
        UnparsedPublicKey::new(&ED25519, root_public_key)
            .verify(&auth_msg, &token.authority.signature)
            .map_err(|_| anyhow!(Error::Denied))?;
        let claims: BiscuitAuthorityClaims = serde_json::from_slice(&token.authority.payload)?;
        claims.validate()?;

        let mut effective_revs = claims.allowed_revs.clone();
        let mut effective_rights = claims.rights.clone();
        let mut current_pubkey = token.authority.next_pubkey.as_slice();
        let mut prev_sig = token.authority.signature.as_slice();

        for sealed in &token.blocks {
            let msg = block_signing_message(prev_sig, &sealed.payload, &sealed.next_pubkey);
            UnparsedPublicKey::new(&ED25519, current_pubkey)
                .verify(&msg, &sealed.signature)
                .map_err(|_| anyhow!(Error::Denied))?;
            let block: AttenuationBlock = serde_json::from_slice(&sealed.payload)?;
            ensure!(block.injected_facts.is_empty(), Error::Denied);
            apply_attenuation_checks(
                &block.checks,
                &claims,
                now_unix_secs,
                &mut effective_revs,
                &mut effective_rights,
            )?;
            current_pubkey = sealed.next_pubkey.as_slice();
            prev_sig = sealed.signature.as_slice();
        }

        let seal_msg = final_seal_signing_message(prev_sig, token.blocks.len());
        UnparsedPublicKey::new(&ED25519, current_pubkey)
            .verify(&seal_msg, &token.final_seal)
            .map_err(|_| anyhow!(Error::Denied))?;

        ensure!(claims.tenant_id == expected_tenant, Error::Denied);
        ensure!(claims.task_id == expected_task, Error::Denied);
        ensure!(claims.gate_epoch == current_gate_epoch, Error::Denied);
        ensure!(
            now_unix_secs >= claims.issued_at && now_unix_secs <= claims.expires_at,
            Error::Denied
        );
        ensure!(!effective_revs.is_empty(), Error::Denied);
        ensure!(effective_rights.contains(required_right), Error::Denied);

        Ok(PgSessionScope {
            tenant_id: claims.tenant_id,
            task_id: claims.task_id,
            module_family: claims.module_family,
            gate_epoch: claims.gate_epoch,
            allowed_revs: effective_revs,
        })
    }
}

fn apply_attenuation_checks(
    checks: &[AttenuationCheck],
    claims: &BiscuitAuthorityClaims,
    now_unix_secs: u64,
    effective_revs: &mut BTreeSet<String>,
    effective_rights: &mut BTreeSet<String>,
) -> Result<()> {
    for check in checks {
        match check {
            AttenuationCheck::RestrictRevs(revs) => {
                effective_revs.retain(|r| revs.contains(r));
            }
            AttenuationCheck::RestrictOperations(ops) => {
                effective_rights.retain(|r| ops.contains(r));
            }
            AttenuationCheck::RequireTenant(t) => {
                ensure!(t == &claims.tenant_id, Error::Denied);
            }
            AttenuationCheck::RequireTask(t) => {
                ensure!(t == &claims.task_id, Error::Denied);
            }
            AttenuationCheck::RequireMaxEpoch(max_ep) => {
                ensure!(claims.gate_epoch <= *max_ep, Error::Denied);
            }
            AttenuationCheck::RequireExpiresBefore(ts) => {
                ensure!(now_unix_secs <= *ts, Error::Denied);
            }
        }
    }
    Ok(())
}
