//! Offline Biscuit-v3-style Ed25519 chained-block attenuation tokens and Datalog
//! monotonicity verifier (Barrier 1 for `narrowing_only` domain modules).
//!
//! Uses `ring::signature` (`Ed25519`) directly because `biscuit-auth` is not vendored
//! in the offline Cargo cache. Cryptographic guarantees match chained ephemeral key
//! attenuation: blocks `>= 1` can only narrow scope and never inject `right(...)` facts.

use anyhow::{Result, anyhow, ensure};
use ring::rand::SystemRandom;
use ring::signature::{ED25519, Ed25519KeyPair, KeyPair, UnparsedPublicKey};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::fmt;
use unidock_model::{Error, id};

pub const MIN_BISCUIT_TTL_SECS: u64 = 60;
pub const MAX_BISCUIT_TTL_SECS: u64 = 300;
const AUTHORITY_DOMAIN: &[u8] = b"unidock-biscuit-auth/1";
const BLOCK_DOMAIN: &[u8] = b"unidock-biscuit-block/1";

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct BiscuitAuthorityClaims {
    pub tenant_id: String,
    pub task_id: String,
    pub module_family: String,
    pub gate_epoch: i64,
    pub allowed_revs: BTreeSet<String>,
    pub rights: BTreeSet<String>,
    pub issued_at: u64,
    pub expires_at: u64,
}

impl BiscuitAuthorityClaims {
    pub fn validate(&self) -> Result<()> {
        ensure!(
            id(&self.tenant_id)
                && id(&self.task_id)
                && id(&self.module_family)
                && self.gate_epoch >= 1
                && !self.allowed_revs.is_empty()
                && !self.rights.is_empty()
                && self.allowed_revs.iter().all(|r| id(r))
                && self.rights.iter().all(|r| id(r))
                && self.expires_at > self.issued_at,
            Error::BadSchema
        );
        let ttl = self.expires_at - self.issued_at;
        ensure!(
            (MIN_BISCUIT_TTL_SECS..=MAX_BISCUIT_TTL_SECS).contains(&ttl),
            Error::Denied
        );
        Ok(())
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub enum AttenuationCheck {
    RestrictRevs(BTreeSet<String>),
    RestrictOperations(BTreeSet<String>),
    RequireTenant(String),
    RequireTask(String),
    RequireMaxEpoch(i64),
    RequireExpiresBefore(u64),
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct AttenuationBlock {
    pub checks: Vec<AttenuationCheck>,
    pub injected_facts: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
struct SealedAuthority {
    payload: Vec<u8>,
    next_pubkey: Vec<u8>,
    signature: Vec<u8>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
struct SealedBlock {
    payload: Vec<u8>,
    next_pubkey: Vec<u8>,
    signature: Vec<u8>,
}

/// Opaque chained Ed25519 capability token. Always redacted in logs (`Debug`/`Display`).
#[derive(Clone, Serialize, Deserialize)]
pub struct BiscuitToken {
    authority: SealedAuthority,
    blocks: Vec<SealedBlock>,
    #[serde(skip_serializing_if = "Option::is_none")]
    next_secret_pkcs8: Option<Vec<u8>>,
}

impl fmt::Debug for BiscuitToken {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("BiscuitToken([REDACTED])")
    }
}

impl fmt::Display for BiscuitToken {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("BiscuitToken([REDACTED])")
    }
}

impl BiscuitToken {
    /// Appends a narrowing-only third-party/attenuation block signed by the chained ephemeral key.
    pub fn attenuate(&self, block: &AttenuationBlock) -> Result<Self> {
        let current_pkcs8 = self
            .next_secret_pkcs8
            .as_deref()
            .ok_or_else(|| anyhow!(Error::Denied))?;
        let current_kp = Ed25519KeyPair::from_pkcs8(current_pkcs8)
            .map_err(|_| anyhow!("invalid ephemeral key"))?;
        let payload = serde_json::to_vec(block)?;
        let rng = SystemRandom::new();
        let next_pkcs8 =
            Ed25519KeyPair::generate_pkcs8(&rng).map_err(|_| anyhow!("ed25519 keygen failed"))?;
        let next_kp = Ed25519KeyPair::from_pkcs8(next_pkcs8.as_ref())
            .map_err(|_| anyhow!("invalid generated key"))?;
        let next_pubkey = next_kp.public_key().as_ref().to_vec();

        let prev_sig = self
            .blocks
            .last()
            .map_or(self.authority.signature.as_slice(), |b| {
                b.signature.as_slice()
            });
        let msg = block_signing_message(prev_sig, &payload, &next_pubkey);
        let signature = current_kp.sign(&msg).as_ref().to_vec();

        let mut blocks = self.blocks.clone();
        blocks.push(SealedBlock {
            payload,
            next_pubkey,
            signature,
        });
        Ok(Self {
            authority: self.authority.clone(),
            blocks,
            next_secret_pkcs8: Some(next_pkcs8.as_ref().to_vec()),
        })
    }

    /// Strips the ephemeral attenuation secret before sending the token across a trust boundary.
    pub fn seal_readonly(&self) -> Self {
        Self {
            authority: self.authority.clone(),
            blocks: self.blocks.clone(),
            next_secret_pkcs8: None,
        }
    }

    /// Encodes a portable wire representation prefixed with `bsct1.` for log redaction matching.
    pub fn to_wire_string(&self) -> Result<String> {
        let raw = serde_json::to_vec(&self.seal_readonly())?;
        Ok(format!("bsct1.{}", hex::encode(raw)))
    }

    /// Parses a wire representation produced by `to_wire_string`.
    pub fn from_wire_string(encoded: &str) -> Result<Self> {
        let hex_part = encoded
            .strip_prefix("bsct1.")
            .ok_or_else(|| anyhow!(Error::BadSchema))?;
        let raw = hex::decode(hex_part).map_err(|_| anyhow!(Error::BadSchema))?;
        Ok(serde_json::from_slice(&raw)?)
    }
}

pub struct BiscuitKeyPair {
    pair: Ed25519KeyPair,
}

impl BiscuitKeyPair {
    pub fn generate() -> Result<Self> {
        let rng = SystemRandom::new();
        let doc = Ed25519KeyPair::generate_pkcs8(&rng)
            .map_err(|_| anyhow!("ed25519 root keygen failed"))?;
        let pair =
            Ed25519KeyPair::from_pkcs8(doc.as_ref()).map_err(|_| anyhow!("invalid root key"))?;
        Ok(Self { pair })
    }

    pub fn public_key_bytes(&self) -> Vec<u8> {
        self.pair.public_key().as_ref().to_vec()
    }

    pub fn mint(&self, claims: &BiscuitAuthorityClaims) -> Result<BiscuitToken> {
        claims.validate()?;
        let payload = serde_json::to_vec(claims)?;
        let rng = SystemRandom::new();
        let next_pkcs8 = Ed25519KeyPair::generate_pkcs8(&rng)
            .map_err(|_| anyhow!("ed25519 ephemeral keygen failed"))?;
        let next_kp = Ed25519KeyPair::from_pkcs8(next_pkcs8.as_ref())
            .map_err(|_| anyhow!("invalid ephemeral key"))?;
        let next_pubkey = next_kp.public_key().as_ref().to_vec();
        let msg = authority_signing_message(&payload, &next_pubkey);
        let signature = self.pair.sign(&msg).as_ref().to_vec();
        Ok(BiscuitToken {
            authority: SealedAuthority {
                payload,
                next_pubkey,
                signature,
            },
            blocks: Vec::new(),
            next_secret_pkcs8: Some(next_pkcs8.as_ref().to_vec()),
        })
    }
}

/// Verified session scope derived strictly from a validated Biscuit token (never caller input).
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct PgSessionScope {
    pub tenant_id: String,
    pub task_id: String,
    pub module_family: String,
    pub gate_epoch: i64,
    pub allowed_revs: BTreeSet<String>,
}

pub struct BiscuitAuthorizer;

impl BiscuitAuthorizer {
    /// Verifies the Ed25519 signature chain, monotonic Datalog attenuation rules,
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
        // 1. Verify root authority block.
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

        // 2. Verify every chained attenuation block and forbid authority escalation.
        for sealed in &token.blocks {
            let msg = block_signing_message(prev_sig, &sealed.payload, &sealed.next_pubkey);
            UnparsedPublicKey::new(&ED25519, current_pubkey)
                .verify(&msg, &sealed.signature)
                .map_err(|_| anyhow!(Error::Denied))?;
            let block: AttenuationBlock = serde_json::from_slice(&sealed.payload)?;
            for fact in &block.injected_facts {
                ensure!(!is_forbidden_injected_fact(fact), Error::Denied);
            }
            for check in &block.checks {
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
            current_pubkey = sealed.next_pubkey.as_slice();
            prev_sig = sealed.signature.as_slice();
        }

        // 3. Enforce exact ambient bindings and freshness.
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

fn is_forbidden_injected_fact(fact: &str) -> bool {
    let norm = fact.trim().to_ascii_lowercase().replace(' ', "");
    norm.starts_with("right(")
        || norm.starts_with("grant(")
        || norm.starts_with("allow_corpus_scan")
        || norm.starts_with("tenant(")
        || norm.starts_with("epoch(")
        || norm.starts_with("allowed_rev(")
        || norm.contains("right(")
}

fn authority_signing_message(payload: &[u8], next_pubkey: &[u8]) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(AUTHORITY_DOMAIN);
    h.update((payload.len() as u64).to_be_bytes());
    h.update(payload);
    h.update((next_pubkey.len() as u64).to_be_bytes());
    h.update(next_pubkey);
    h.finalize().into()
}

fn block_signing_message(prev_sig: &[u8], payload: &[u8], next_pubkey: &[u8]) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(BLOCK_DOMAIN);
    h.update((prev_sig.len() as u64).to_be_bytes());
    h.update(prev_sig);
    h.update((payload.len() as u64).to_be_bytes());
    h.update(payload);
    h.update((next_pubkey.len() as u64).to_be_bytes());
    h.update(next_pubkey);
    h.finalize().into()
}

/// Scrubs any `bsct1.<hex>` capability tokens or `biscuit=<val>` parameters from log lines.
pub fn redact_biscuit_tokens(line: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut rest = line;
    while let Some(pos) = rest.find("bsct1.") {
        out.push_str(&rest[..pos]);
        out.push_str("[REDACTED]");
        let after = &rest[pos + "bsct1.".len()..];
        let skip = after
            .bytes()
            .take_while(|b| b.is_ascii_hexdigit() || *b == b'-' || *b == b'_')
            .count();
        rest = &after[skip..];
    }
    out.push_str(rest);
    if !out.contains("biscuit=") {
        return out;
    }
    let mut final_out = String::with_capacity(out.len());
    let mut r = out.as_str();
    while let Some(pos) = r.find("biscuit=") {
        final_out.push_str(&r[..pos + "biscuit=".len()]);
        final_out.push_str("[REDACTED]");
        let after = &r[pos + "biscuit=".len()..];
        let skip = after
            .bytes()
            .take_while(|b| !b.is_ascii_whitespace() && *b != b'&' && *b != b';' && *b != b',')
            .count();
        r = &after[skip..];
    }
    final_out.push_str(r);
    final_out
}

#[cfg(test)]
mod tests {
    use super::*;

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

        let scope = BiscuitAuthorizer::authorize(
            &narrowed.seal_readonly(),
            &kp.public_key_bytes(),
            "tenant_a",
            "task_1",
            7,
            "analyze",
            now + 30,
        )
        .unwrap();
        assert_eq!(scope.allowed_revs, BTreeSet::from(["rev_1".into()]));

        // Read right was narrowed away.
        assert!(
            BiscuitAuthorizer::authorize(
                &narrowed,
                &kp.public_key_bytes(),
                "tenant_a",
                "task_1",
                7,
                "read",
                now + 30,
            )
            .is_err()
        );

        // Tenant spoofing fails closed.
        assert!(
            BiscuitAuthorizer::authorize(
                &narrowed,
                &kp.public_key_bytes(),
                "tenant_b",
                "task_1",
                7,
                "analyze",
                now + 30,
            )
            .is_err()
        );

        // Stale epoch fails closed.
        assert!(
            BiscuitAuthorizer::authorize(
                &narrowed,
                &kp.public_key_bytes(),
                "tenant_a",
                "task_1",
                8,
                "analyze",
                now + 30,
            )
            .is_err()
        );

        // Expired token fails closed.
        assert!(
            BiscuitAuthorizer::authorize(
                &narrowed,
                &kp.public_key_bytes(),
                "tenant_a",
                "task_1",
                7,
                "analyze",
                now + 121,
            )
            .is_err()
        );

        // Log redaction.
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
    fn biscuit_rejects_injected_right_and_bad_ttl_and_tamper() {
        let now = 1_700_000_000;
        let kp = BiscuitKeyPair::generate().unwrap();
        let mut too_long = base_claims(now);
        too_long.expires_at = now + 301;
        assert!(kp.mint(&too_long).is_err());

        let token = kp.mint(&base_claims(now)).unwrap();
        let evil = token
            .attenuate(&AttenuationBlock {
                checks: vec![],
                injected_facts: vec!["right(\"rev_secret\", \"write\")".into()],
            })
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

        // Tampered signature rejected.
        let mut tampered = token.clone();
        tampered.authority.signature[0] ^= 0xff;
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
}
