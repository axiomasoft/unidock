//! Chained Ed25519 Biscuit token minting, attenuation, sealing, and wire encoding.

use anyhow::{Result, anyhow, ensure};
use ring::rand::SystemRandom;
use ring::signature::{Ed25519KeyPair, KeyPair};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::fmt;
use unidock_model::{Error, id};

pub const MIN_BISCUIT_TTL_SECS: u64 = 60;
pub const MAX_BISCUIT_TTL_SECS: u64 = 300;
pub const MAX_WIRE_BYTES: usize = 64 * 1024;
pub const MAX_ATTENUATION_BLOCKS: usize = 32;
const AUTHORITY_DOMAIN: &[u8] = b"unidock-biscuit-auth/1";
const BLOCK_DOMAIN: &[u8] = b"unidock-biscuit-block/1";
const FINAL_SEAL_DOMAIN: &[u8] = b"unidock-biscuit-final-seal/1";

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
pub(super) struct SealedAuthority {
    pub(super) payload: Vec<u8>,
    pub(super) next_pubkey: Vec<u8>,
    pub(super) signature: Vec<u8>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub(super) struct SealedBlock {
    pub(super) payload: Vec<u8>,
    pub(super) next_pubkey: Vec<u8>,
    pub(super) signature: Vec<u8>,
}

fn zeroize_bytes(buf: &mut [u8]) {
    for b in buf {
        // SAFETY: `b` points to a valid, aligned, exclusively borrowed byte inside `buf`.
        // Volatile write prevents dead-store elimination during ephemeral key destruction.
        unsafe { std::ptr::write_volatile(b, 0) };
    }
    std::sync::atomic::compiler_fence(std::sync::atomic::Ordering::SeqCst);
}

/// Opaque chained Ed25519 capability token. Always redacted in logs (`Debug`/`Display`).
#[derive(Clone, Serialize, Deserialize)]
pub struct BiscuitToken {
    pub(super) authority: SealedAuthority,
    pub(super) blocks: Vec<SealedBlock>,
    #[serde(default)]
    pub(super) final_seal: Vec<u8>,
    #[serde(skip)]
    pub(super) next_secret_pkcs8: Option<Vec<u8>>,
}

impl Drop for BiscuitToken {
    fn drop(&mut self) {
        if let Some(ref mut secret) = self.next_secret_pkcs8 {
            zeroize_bytes(secret);
        }
    }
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
    fn last_signature(&self) -> &[u8] {
        self.blocks
            .last()
            .map_or(self.authority.signature.as_slice(), |b| {
                b.signature.as_slice()
            })
    }

    /// Appends a narrowing-only third-party/attenuation block signed by the chained ephemeral key.
    pub fn attenuate(&self, block: &AttenuationBlock) -> Result<Self> {
        ensure!(self.final_seal.is_empty(), Error::Denied);
        ensure!(self.blocks.len() < MAX_ATTENUATION_BLOCKS, Error::Limit);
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

        let prev_sig = self.last_signature();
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
            final_seal: Vec::new(),
            next_secret_pkcs8: Some(next_pkcs8.as_ref().to_vec()),
        })
    }

    /// Cryptographically seals the chain with the terminal ephemeral key and strips secret material
    /// before sending the token across a trust boundary.
    pub fn seal_readonly(&self) -> Result<Self> {
        if !self.final_seal.is_empty() && self.next_secret_pkcs8.is_none() {
            return Ok(Self {
                authority: self.authority.clone(),
                blocks: self.blocks.clone(),
                final_seal: self.final_seal.clone(),
                next_secret_pkcs8: None,
            });
        }
        ensure!(self.final_seal.is_empty(), Error::Denied);
        let current_pkcs8 = self
            .next_secret_pkcs8
            .as_deref()
            .ok_or_else(|| anyhow!(Error::Denied))?;
        let current_kp = Ed25519KeyPair::from_pkcs8(current_pkcs8)
            .map_err(|_| anyhow!("invalid ephemeral key"))?;
        let seal_msg = final_seal_signing_message(self.last_signature(), self.blocks.len());
        let final_seal = current_kp.sign(&seal_msg).as_ref().to_vec();
        Ok(Self {
            authority: self.authority.clone(),
            blocks: self.blocks.clone(),
            final_seal,
            next_secret_pkcs8: None,
        })
    }

    /// Seals this token in place and immediately zeroizes and discards its ephemeral secret key.
    pub fn seal_in_place(&mut self) -> Result<()> {
        if !self.final_seal.is_empty() && self.next_secret_pkcs8.is_none() {
            return Ok(());
        }
        ensure!(self.final_seal.is_empty(), Error::Denied);
        let seal_msg = final_seal_signing_message(self.last_signature(), self.blocks.len());
        let current_pkcs8 = self
            .next_secret_pkcs8
            .as_deref()
            .ok_or_else(|| anyhow!(Error::Denied))?;
        let current_kp = Ed25519KeyPair::from_pkcs8(current_pkcs8)
            .map_err(|_| anyhow!("invalid ephemeral key"))?;
        self.final_seal = current_kp.sign(&seal_msg).as_ref().to_vec();
        if let Some(ref mut secret) = self.next_secret_pkcs8 {
            zeroize_bytes(secret);
        }
        self.next_secret_pkcs8 = None;
        Ok(())
    }

    /// Encodes a portable wire representation prefixed with `bsct1.` for log redaction matching.
    pub fn to_wire_string(&self) -> Result<String> {
        let sealed = self.seal_readonly()?;
        let raw = serde_json::to_vec(&sealed)?;
        let wire = format!("bsct1.{}", hex::encode(raw));
        ensure!(wire.len() <= MAX_WIRE_BYTES, Error::Limit);
        Ok(wire)
    }

    /// Parses a wire representation produced by `to_wire_string`.
    pub fn from_wire_string(encoded: &str) -> Result<Self> {
        ensure!(encoded.len() <= MAX_WIRE_BYTES, Error::Limit);
        let hex_part = encoded
            .strip_prefix("bsct1.")
            .ok_or_else(|| anyhow!(Error::BadSchema))?;
        let raw = hex::decode(hex_part).map_err(|_| anyhow!(Error::BadSchema))?;
        let token: Self = serde_json::from_slice(&raw)?;
        ensure!(token.blocks.len() <= MAX_ATTENUATION_BLOCKS, Error::Limit);
        Ok(token)
    }

    #[cfg(test)]
    pub(super) fn tamper_authority_sig_for_test(&mut self) {
        self.authority.signature[0] ^= 0xff;
    }

    #[cfg(test)]
    pub(super) fn clear_blocks_for_test(&mut self) {
        self.blocks.clear();
    }

    #[cfg(test)]
    pub(super) fn clear_final_seal_for_test(&mut self) {
        self.final_seal.clear();
    }

    #[cfg(test)]
    pub(super) fn duplicate_first_block_for_test(&mut self) {
        self.blocks.push(self.blocks[0].clone());
    }

    #[cfg(test)]
    pub(super) fn has_ephemeral_secret(&self) -> bool {
        self.next_secret_pkcs8.is_some()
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
            final_seal: Vec::new(),
            next_secret_pkcs8: Some(next_pkcs8.as_ref().to_vec()),
        })
    }
}

pub(super) fn authority_signing_message(payload: &[u8], next_pubkey: &[u8]) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(AUTHORITY_DOMAIN);
    h.update((payload.len() as u64).to_be_bytes());
    h.update(payload);
    h.update((next_pubkey.len() as u64).to_be_bytes());
    h.update(next_pubkey);
    h.finalize().into()
}

pub(super) fn block_signing_message(
    prev_sig: &[u8],
    payload: &[u8],
    next_pubkey: &[u8],
) -> [u8; 32] {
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

pub(super) fn final_seal_signing_message(last_sig: &[u8], block_count: usize) -> [u8; 32] {
    let mut h = Sha256::new();
    h.update(FINAL_SEAL_DOMAIN);
    h.update((last_sig.len() as u64).to_be_bytes());
    h.update(last_sig);
    h.update((block_count as u64).to_be_bytes());
    h.finalize().into()
}
