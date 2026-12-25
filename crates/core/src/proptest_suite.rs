//! Deterministic property-based tests (SplitMix64 PRNG, >=200 cases per property, zero extra deps).
use crate::blocks::SegmentAssembler;
use crate::hardening::{LoadShedder, Pressure, Priority};
use crate::net_policy::is_forbidden_ipv4;
use crate::numbers::extract_numbers;
use crate::shredding::{Dek, open, seal};
use serde_json::json;
use std::net::Ipv4Addr;
use unidock_model::{Error, hash};

struct Rng(u64);
impl Rng {
    fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e3779b97f4a7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d049bb133111eb);
        z ^ (z >> 31)
    }
    fn next_range(&mut self, max: u64) -> u64 {
        self.next_u64() % max
    }
    fn next_bytes(&mut self, len: usize) -> Vec<u8> {
        (0..len).map(|_| (self.next_u64() & 0xff) as u8).collect()
    }
}

#[test]
fn prop_russian_decimal_extraction_round_trip() {
    let mut rng = Rng(20261225);
    for _ in 0..300 {
        let int_part = rng.next_range(10_000_000);
        let frac_part = rng.next_range(10_000);
        let lex = format!("{int_part},{frac_part:04}");
        let expected = format!("{int_part}.{frac_part:04}");
        let text = format!("Позиция: {lex} руб.");
        let found = extract_numbers(&text);
        assert!(!found.is_empty(), "expected number in {text}");
        assert_eq!(found[0].value, expected, "input={text}");
    }
}

#[test]
fn prop_shredding_round_trip_and_single_bit_tamper() {
    let mut rng = Rng(0x5eed_152f);
    for i in 0..250 {
        let key_bytes: [u8; 32] = rng.next_bytes(32).try_into().unwrap();
        let mut dek = Dek(key_bytes);
        if dek.is_zeroized() {
            dek.0[0] = 1;
        }
        let nonce: [u8; 16] = rng.next_bytes(16).try_into().unwrap();
        let len = (rng.next_range(256) + 1) as usize;
        let pt = rng.next_bytes(len);
        let obj = format!("obj_{i}");
        let env = seal(&obj, &dek, nonce, &pt).unwrap();
        assert_eq!(open(&env, &dek).unwrap(), pt);

        // Single-bit flip in ciphertext MUST fail authentication.
        let mut bad = env.clone();
        let pos = rng.next_range(len as u64) as usize;
        let bit = 1u8 << (rng.next_range(8) as u8);
        bad.ciphertext[pos] ^= bit;
        assert_eq!(open(&bad, &dek), Err(Error::Corrupt));
    }
}

#[test]
fn prop_load_shedder_never_drops_p0_and_is_monotonic() {
    let mut rng = Rng(0xc0de_2102);
    for _ in 0..250 {
        let mut s = LoadShedder::new();
        let q = rng.next_range(101) as f64 / 100.0;
        let d = rng.next_range(101) as f64 / 100.0;
        let m = rng.next_range(101) as f64 / 100.0;
        let p = Pressure::new(q, d, m);
        assert!(s.admit(Priority::P0, p).is_ok());
        let p1 = s.admit(Priority::P1, p).is_ok();
        let p2 = s.admit(Priority::P2, p).is_ok();
        let p3 = s.admit(Priority::P3, p).is_ok();
        if p3 {
            assert!(p2 && p1);
        }
        if p2 {
            assert!(p1);
        }
    }
}

#[test]
fn prop_segment_assembler_handles_random_chunking() {
    let mut rng = Rng(0xb10c_0001);
    for i in 0..200 {
        let payload_len = (rng.next_range(300) + 1) as usize;
        let text: String = (0..payload_len)
            .map(|k| char::from(b'a' + ((k as u64 + rng.next_range(26)) % 26) as u8))
            .collect();
        let row_num = (i + 1) as u64;
        let doc = json!({"row": row_num, "text": text});
        let payload = serde_json::to_string(&doc).unwrap();
        let record_sha = hash(&payload);
        let root_key = format!("p1-row{row_num}");
        let mut asm = SegmentAssembler::default();
        let mut start = 0usize;
        let mut seg = 0u64;
        let mut assembled = None;
        while start < payload.len() {
            let step = (rng.next_range(64) + 1) as usize;
            let end = (start + step).min(payload.len());
            let last = end == payload.len();
            let chunk = json!({
                "row": row_num,
                "record": record_sha,
                "segment": seg,
                "range": [start, end],
                "last": last,
                "fragment": &payload[start..end],
            });
            let seg_key = if seg == 0 {
                root_key.clone()
            } else {
                format!("{root_key}-s{seg}")
            };
            assembled = asm
                .push("p1", &seg_key, &chunk, false)
                .expect("random chunking must assemble");
            seg += 1;
            start = end;
        }
        let (got_key, got_val, got_hidden) = assembled.expect("final chunk must yield value");
        assert_eq!(got_key, root_key, "case {i}");
        assert_eq!(got_val, doc, "case {i}");
        assert!(!got_hidden, "case {i}");
    }
}

#[test]
fn prop_net_policy_blocks_all_non_public_ipv4() {
    let mut rng = Rng(0x55af_0007);
    for _ in 0..300 {
        let a = rng.next_range(256) as u8;
        let b = rng.next_range(256) as u8;
        let c = rng.next_range(256) as u8;
        let d = rng.next_range(256) as u8;
        let ip = Ipv4Addr::new(a, b, c, d);
        let non_public = a == 10
            || a == 127
            || a == 0
            || (a == 172 && (16..=31).contains(&b))
            || (a == 192 && b == 168)
            || (a == 169 && b == 254)
            || (a == 100 && (64..=127).contains(&b))
            || a >= 224;
        if non_public {
            assert!(is_forbidden_ipv4(ip), "expected forbidden IPv4: {ip}");
        }
    }
}
