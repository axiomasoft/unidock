//! Optional per-object DEK crypto-shredding primitives (Encrypt-then-MAC over SHA-256).
//!
//! Uses only `fasynthes_model::sha` (already in `Cargo.lock`) with RFC 2104 HMAC-SHA256
//! and SHA-256 CTR stream encryption so offline locked builds add zero external crates.
use fasynthes_model::{Error, sha};
use serde::{Deserialize, Serialize};

pub const ENVELOPE_VERSION: u8 = 1;
const BLOCK_SIZE: usize = 64;

/// 256-bit per-object Data Encryption Key (DEK).
#[derive(Clone, PartialEq, Eq)]
pub struct Dek(pub [u8; 32]);

impl Drop for Dek {
    fn drop(&mut self) {
        self.zeroize();
    }
}

impl Dek {
    pub fn zeroize(&mut self) {
        for b in &mut self.0 {
            // Volatile write prevents dead-store elimination during key destruction.
            unsafe { std::ptr::write_volatile(b, 0) };
        }
        std::sync::atomic::compiler_fence(std::sync::atomic::Ordering::SeqCst);
    }

    pub fn is_zeroized(&self) -> bool {
        self.0.iter().all(|&b| b == 0)
    }

    pub fn as_bytes(&self) -> &[u8; 32] {
        &self.0
    }
}

impl std::fmt::Debug for Dek {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Dek([REDACTED])")
    }
}

/// Self-contained authenticated envelope safe to store on WORM backups.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ShredEnvelope {
    pub version: u8,
    pub object_id: String,
    pub nonce: [u8; 16],
    pub ciphertext: Vec<u8>,
    pub tag: [u8; 32],
}

fn sha256_array(data: &[u8]) -> [u8; 32] {
    let out = sha(data);
    let mut arr = [0u8; 32];
    arr.copy_from_slice(&out);
    arr
}

/// Standard RFC 2104 HMAC-SHA256.
pub fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let mut key_block = [0u8; BLOCK_SIZE];
    if key.len() > BLOCK_SIZE {
        let hashed = sha256_array(key);
        key_block[..32].copy_from_slice(&hashed);
    } else {
        key_block[..key.len()].copy_from_slice(key);
    }
    let mut inner = Vec::with_capacity(BLOCK_SIZE + msg.len());
    for &b in &key_block {
        inner.push(b ^ 0x36);
    }
    inner.extend_from_slice(msg);
    let inner_hash = sha256_array(&inner);

    let mut outer = Vec::with_capacity(BLOCK_SIZE + 32);
    for &b in &key_block {
        outer.push(b ^ 0x5c);
    }
    outer.extend_from_slice(&inner_hash);
    sha256_array(&outer)
}

fn derive_subkeys(dek: &Dek, object_id: &str) -> ([u8; 32], [u8; 32]) {
    let mut enc_ctx = Vec::with_capacity(4 + object_id.len());
    enc_ctx.extend_from_slice(b"enc|");
    enc_ctx.extend_from_slice(object_id.as_bytes());
    let mut mac_ctx = Vec::with_capacity(4 + object_id.len());
    mac_ctx.extend_from_slice(b"mac|");
    mac_ctx.extend_from_slice(object_id.as_bytes());
    (
        hmac_sha256(dek.as_bytes(), &enc_ctx),
        hmac_sha256(dek.as_bytes(), &mac_ctx),
    )
}

fn xor_stream(enc_key: &[u8; 32], nonce: &[u8; 16], data: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(data.len());
    let mut buf = [0u8; 32 + 16 + 8];
    buf[..32].copy_from_slice(enc_key);
    buf[32..48].copy_from_slice(nonce);
    for (idx, chunk) in data.chunks(32).enumerate() {
        buf[48..56].copy_from_slice(&(idx as u64).to_be_bytes());
        let ks = sha256_array(&buf);
        for (&p, &k) in chunk.iter().zip(ks.iter()) {
            out.push(p ^ k);
        }
    }
    out
}

fn auth_tag(
    mac_key: &[u8; 32],
    version: u8,
    object_id: &str,
    nonce: &[u8; 16],
    ciphertext: &[u8],
) -> [u8; 32] {
    let mut mac_input = Vec::with_capacity(1 + 4 + object_id.len() + 16 + 8 + ciphertext.len());
    mac_input.push(version);
    mac_input.extend_from_slice(&(object_id.len() as u32).to_be_bytes());
    mac_input.extend_from_slice(object_id.as_bytes());
    mac_input.extend_from_slice(nonce);
    mac_input.extend_from_slice(&(ciphertext.len() as u64).to_be_bytes());
    mac_input.extend_from_slice(ciphertext);
    hmac_sha256(mac_key, &mac_input)
}

fn constant_time_eq(a: &[u8; 32], b: &[u8; 32]) -> bool {
    let mut diff = 0u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

pub fn seal(
    object_id: &str,
    dek: &Dek,
    nonce: [u8; 16],
    plaintext: &[u8],
) -> Result<ShredEnvelope, Error> {
    if object_id.is_empty() || dek.is_zeroized() {
        return Err(Error::Denied);
    }
    let (enc_key, mac_key) = derive_subkeys(dek, object_id);
    let ciphertext = xor_stream(&enc_key, &nonce, plaintext);
    let tag = auth_tag(&mac_key, ENVELOPE_VERSION, object_id, &nonce, &ciphertext);
    Ok(ShredEnvelope {
        version: ENVELOPE_VERSION,
        object_id: object_id.to_owned(),
        nonce,
        ciphertext,
        tag,
    })
}

pub fn open(envelope: &ShredEnvelope, dek: &Dek) -> Result<Vec<u8>, Error> {
    if envelope.version != ENVELOPE_VERSION || envelope.object_id.is_empty() {
        return Err(Error::BadSchema);
    }
    if dek.is_zeroized() {
        return Err(Error::Denied);
    }
    let (enc_key, mac_key) = derive_subkeys(dek, &envelope.object_id);
    let expected_tag = auth_tag(
        &mac_key,
        envelope.version,
        &envelope.object_id,
        &envelope.nonce,
        &envelope.ciphertext,
    );
    if !constant_time_eq(&expected_tag, &envelope.tag) {
        return Err(Error::Corrupt);
    }
    Ok(xor_stream(&enc_key, &envelope.nonce, &envelope.ciphertext))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rfc4231_hmac_sha256_vector() {
        // Test case 2 from RFC 4231: key = "Jefe", data = "what do ya want for nothing?"
        let mac = hmac_sha256(b"Jefe", b"what do ya want for nothing?");
        let mac_hex: String = mac.iter().map(|b| format!("{b:02x}")).collect();
        assert_eq!(
            mac_hex,
            "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
        );
    }

    #[test]
    fn seal_open_tamper_and_zeroize() {
        let mut dek = Dek([0x42; 32]);
        let nonce = [0x11; 16];
        let pt = b"personal data payload 152-FZ test";
        let env = seal("obj-1", &dek, nonce, pt).unwrap();
        assert_ne!(env.ciphertext, pt);
        assert_eq!(open(&env, &dek).unwrap(), pt);

        // Tamper ciphertext -> Corrupt
        let mut bad_ct = env.clone();
        bad_ct.ciphertext[0] ^= 0x01;
        assert_eq!(open(&bad_ct, &dek), Err(Error::Corrupt));

        // Wrong object_id binding -> Corrupt
        let mut bad_id = env.clone();
        bad_id.object_id = "obj-2".into();
        assert_eq!(open(&bad_id, &dek), Err(Error::Corrupt));

        // Wrong DEK -> Corrupt
        let other = Dek([0x99; 32]);
        assert_eq!(open(&env, &other), Err(Error::Corrupt));

        // Zeroized DEK -> Denied
        dek.zeroize();
        assert!(dek.is_zeroized());
        assert_eq!(open(&env, &dek), Err(Error::Denied));
    }
}
