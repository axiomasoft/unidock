//! Optional per-object DEK crypto-shredding primitives.
//!
//! Uses `ring::aead::AES_256_GCM` (envelope v2) with per-object HMAC-SHA256 subkey
//! derivation, AAD binding `(version, object_id, nonce)`, constant-time MAC verification
//! via `ring::aead` / `ring::hmac::verify`, and volatile key zeroization on drop.
//! Backward-compatible decryption for legacy v1 envelopes is retained.
use ring::aead::{AES_256_GCM, Aad, LessSafeKey, Nonce, UnboundKey};
use ring::hmac;
use serde::{Deserialize, Serialize};
use unidock_model::{Error, sha};

pub const ENVELOPE_VERSION_V1: u8 = 1;
pub const ENVELOPE_VERSION: u8 = 2;
const GCM_TAG_LEN: usize = 16;

fn zeroize_slice(buf: &mut [u8]) {
    for b in buf {
        // SAFETY: `b` points to a valid, aligned, exclusively borrowed byte inside `buf`.
        // Volatile write prevents dead-store elimination during key destruction.
        unsafe { std::ptr::write_volatile(b, 0) };
    }
    std::sync::atomic::compiler_fence(std::sync::atomic::Ordering::SeqCst);
}

struct ZeroizingBuf<const N: usize>([u8; N]);

impl<const N: usize> Drop for ZeroizingBuf<N> {
    fn drop(&mut self) {
        zeroize_slice(&mut self.0);
    }
}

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
        zeroize_slice(&mut self.0);
    }

    pub fn is_zeroized(&self) -> bool {
        self.0.iter().fold(0u8, |acc, &b| acc | b) == 0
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

/// Standard RFC 2104 HMAC-SHA256 backed by `ring::hmac`.
pub fn hmac_sha256(key: &[u8], msg: &[u8]) -> [u8; 32] {
    let hmac_key = hmac::Key::new(hmac::HMAC_SHA256, key);
    let tag = hmac::sign(&hmac_key, msg);
    let mut out = [0u8; 32];
    out.copy_from_slice(tag.as_ref());
    out
}

fn derive_v2_aead_key(dek: &Dek, object_id: &str) -> Result<LessSafeKey, Error> {
    let mut ctx = Vec::with_capacity(19 + object_id.len());
    ctx.extend_from_slice(b"aes-256-gcm-v2-key|");
    ctx.extend_from_slice(object_id.as_bytes());
    let derived = ZeroizingBuf(hmac_sha256(dek.as_bytes(), &ctx));
    let unbound = UnboundKey::new(&AES_256_GCM, &derived.0).map_err(|_| Error::Corrupt)?;
    Ok(LessSafeKey::new(unbound))
}

fn build_v2_aad(version: u8, object_id: &str, nonce: &[u8; 16]) -> Result<Vec<u8>, Error> {
    let obj_len = u32::try_from(object_id.len()).map_err(|_| Error::BadSchema)?;
    let mut aad = Vec::with_capacity(1 + 4 + object_id.len() + 16);
    aad.push(version);
    aad.extend_from_slice(&obj_len.to_be_bytes());
    aad.extend_from_slice(object_id.as_bytes());
    aad.extend_from_slice(nonce);
    Ok(aad)
}

fn derive_v1_subkeys(dek: &Dek, object_id: &str) -> (ZeroizingBuf<32>, ZeroizingBuf<32>) {
    let mut enc_ctx = Vec::with_capacity(4 + object_id.len());
    enc_ctx.extend_from_slice(b"enc|");
    enc_ctx.extend_from_slice(object_id.as_bytes());
    let mut mac_ctx = Vec::with_capacity(4 + object_id.len());
    mac_ctx.extend_from_slice(b"mac|");
    mac_ctx.extend_from_slice(object_id.as_bytes());
    (
        ZeroizingBuf(hmac_sha256(dek.as_bytes(), &enc_ctx)),
        ZeroizingBuf(hmac_sha256(dek.as_bytes(), &mac_ctx)),
    )
}

fn xor_stream_v1(enc_key: &[u8; 32], nonce: &[u8; 16], data: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(data.len());
    let mut buf = ZeroizingBuf([0u8; 32 + 16 + 8]);
    buf.0[..32].copy_from_slice(enc_key);
    buf.0[32..48].copy_from_slice(nonce);
    for (idx, chunk) in data.chunks(32).enumerate() {
        buf.0[48..56].copy_from_slice(&(idx as u64).to_be_bytes());
        let ks = ZeroizingBuf(sha256_array(&buf.0));
        for (&p, &k) in chunk.iter().zip(ks.0.iter()) {
            out.push(p ^ k);
        }
    }
    out
}

fn v1_mac_input(version: u8, object_id: &str, nonce: &[u8; 16], ciphertext: &[u8]) -> Vec<u8> {
    let mut mac_input = Vec::with_capacity(1 + 4 + object_id.len() + 16 + 8 + ciphertext.len());
    mac_input.push(version);
    mac_input.extend_from_slice(&(object_id.len() as u32).to_be_bytes());
    mac_input.extend_from_slice(object_id.as_bytes());
    mac_input.extend_from_slice(nonce);
    mac_input.extend_from_slice(&(ciphertext.len() as u64).to_be_bytes());
    mac_input.extend_from_slice(ciphertext);
    mac_input
}

#[cfg(test)]
fn auth_tag_v1(
    mac_key: &[u8; 32],
    version: u8,
    object_id: &str,
    nonce: &[u8; 16],
    ciphertext: &[u8],
) -> [u8; 32] {
    let mac_input = v1_mac_input(version, object_id, nonce, ciphertext);
    hmac_sha256(mac_key, &mac_input)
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
    let key = derive_v2_aead_key(dek, object_id)?;
    let aad = build_v2_aad(ENVELOPE_VERSION, object_id, &nonce)?;
    let mut gcm_nonce_bytes = [0u8; 12];
    gcm_nonce_bytes.copy_from_slice(&nonce[..12]);
    let gcm_nonce = Nonce::assume_unique_for_key(gcm_nonce_bytes);
    let mut ciphertext = plaintext.to_vec();
    let gcm_tag = key
        .seal_in_place_separate_tag(gcm_nonce, Aad::from(&aad), &mut ciphertext)
        .map_err(|_| Error::Corrupt)?;
    let mut tag = [0u8; 32];
    tag[..GCM_TAG_LEN].copy_from_slice(gcm_tag.as_ref());
    Ok(ShredEnvelope {
        version: ENVELOPE_VERSION,
        object_id: object_id.to_owned(),
        nonce,
        ciphertext,
        tag,
    })
}

fn open_v2(envelope: &ShredEnvelope, dek: &Dek) -> Result<Vec<u8>, Error> {
    if envelope.tag[GCM_TAG_LEN..].iter().any(|&b| b != 0) {
        return Err(Error::Corrupt);
    }
    let key = derive_v2_aead_key(dek, &envelope.object_id)?;
    let aad = build_v2_aad(envelope.version, &envelope.object_id, &envelope.nonce)?;
    let mut gcm_nonce_bytes = [0u8; 12];
    gcm_nonce_bytes.copy_from_slice(&envelope.nonce[..12]);
    let gcm_nonce = Nonce::assume_unique_for_key(gcm_nonce_bytes);

    let mut combined = Vec::with_capacity(envelope.ciphertext.len() + GCM_TAG_LEN);
    combined.extend_from_slice(&envelope.ciphertext);
    combined.extend_from_slice(&envelope.tag[..GCM_TAG_LEN]);
    let pt_len = key
        .open_in_place(gcm_nonce, Aad::from(&aad), &mut combined)
        .map_err(|_| Error::Corrupt)?
        .len();
    combined.truncate(pt_len);
    Ok(combined)
}

fn open_v1(envelope: &ShredEnvelope, dek: &Dek) -> Result<Vec<u8>, Error> {
    let (enc_key, mac_key) = derive_v1_subkeys(dek, &envelope.object_id);
    let mac_input = v1_mac_input(
        envelope.version,
        &envelope.object_id,
        &envelope.nonce,
        &envelope.ciphertext,
    );
    let hmac_key = hmac::Key::new(hmac::HMAC_SHA256, &mac_key.0);
    if hmac::verify(&hmac_key, &mac_input, &envelope.tag).is_err() {
        return Err(Error::Corrupt);
    }
    Ok(xor_stream_v1(
        &enc_key.0,
        &envelope.nonce,
        &envelope.ciphertext,
    ))
}

pub fn open(envelope: &ShredEnvelope, dek: &Dek) -> Result<Vec<u8>, Error> {
    if envelope.object_id.is_empty() {
        return Err(Error::BadSchema);
    }
    if dek.is_zeroized() {
        return Err(Error::Denied);
    }
    match envelope.version {
        ENVELOPE_VERSION => open_v2(envelope, dek),
        ENVELOPE_VERSION_V1 => open_v1(envelope, dek),
        _ => Err(Error::BadSchema),
    }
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
        assert_eq!(env.version, ENVELOPE_VERSION);
        assert_ne!(env.ciphertext, pt);
        assert_eq!(open(&env, &dek).unwrap(), pt);

        // Tamper ciphertext -> Corrupt
        let mut bad_ct = env.clone();
        bad_ct.ciphertext[0] ^= 0x01;
        assert_eq!(open(&bad_ct, &dek), Err(Error::Corrupt));

        // Tamper nonce (both GCM prefix and AAD suffix) -> Corrupt
        let mut bad_nonce_head = env.clone();
        bad_nonce_head.nonce[0] ^= 0x80;
        assert_eq!(open(&bad_nonce_head, &dek), Err(Error::Corrupt));

        let mut bad_nonce_tail = env.clone();
        bad_nonce_tail.nonce[15] ^= 0x01;
        assert_eq!(open(&bad_nonce_tail, &dek), Err(Error::Corrupt));

        // Tamper tag padding -> Corrupt
        let mut bad_tag_pad = env.clone();
        bad_tag_pad.tag[20] ^= 0x01;
        assert_eq!(open(&bad_tag_pad, &dek), Err(Error::Corrupt));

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

    #[test]
    fn opens_legacy_v1_envelopes_and_rejects_v1_tamper() {
        let dek = Dek([0x55; 32]);
        let nonce = [0x22; 16];
        let pt = b"legacy v1 worm backup bytes";
        let (enc_key, mac_key) = derive_v1_subkeys(&dek, "legacy-1");
        let ciphertext = xor_stream_v1(&enc_key.0, &nonce, pt);
        let tag = auth_tag_v1(
            &mac_key.0,
            ENVELOPE_VERSION_V1,
            "legacy-1",
            &nonce,
            &ciphertext,
        );
        let v1_env = ShredEnvelope {
            version: ENVELOPE_VERSION_V1,
            object_id: "legacy-1".into(),
            nonce,
            ciphertext,
            tag,
        };
        assert_eq!(open(&v1_env, &dek).unwrap(), pt);

        let mut tampered = v1_env.clone();
        tampered.tag[0] ^= 0x01;
        assert_eq!(open(&tampered, &dek), Err(Error::Corrupt));
    }
}
