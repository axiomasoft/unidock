//! Base-10^9 magnitude limb arithmetic for `Decimal256`.

use super::{DecimalError, MAX_LIMBS};
use std::cmp::Ordering;

pub(super) const BASE: u32 = 1_000_000_000;
pub(super) const BASE_U64: u64 = 1_000_000_000;
pub(super) const BASE_DIGITS: usize = 9;

pub(super) fn trim(mag: &mut Vec<u32>) {
    while mag.last() == Some(&0) {
        mag.pop();
    }
}

pub(super) fn decimal_digits_u32(mut v: u32) -> usize {
    let mut n = 1usize;
    while v >= 10 {
        v /= 10;
        n += 1;
    }
    n
}

pub(super) fn digit_len(mag: &[u32]) -> usize {
    match mag.last() {
        None => 0,
        Some(&top) => (mag.len() - 1) * BASE_DIGITS + decimal_digits_u32(top),
    }
}

pub(super) fn cmp_mag(a: &[u32], b: &[u32]) -> Ordering {
    let mut alen = a.len();
    while alen > 0 && a[alen - 1] == 0 {
        alen -= 1;
    }
    let mut blen = b.len();
    while blen > 0 && b[blen - 1] == 0 {
        blen -= 1;
    }
    alen.cmp(&blen).then_with(|| {
        for i in (0..alen).rev() {
            match a[i].cmp(&b[i]) {
                Ordering::Equal => continue,
                ord => return ord,
            }
        }
        Ordering::Equal
    })
}

pub(super) fn add_mag(a: &[u32], b: &[u32]) -> Vec<u32> {
    let n = a.len().max(b.len());
    let mut out = Vec::with_capacity(n + 1);
    let mut carry = 0u64;
    for i in 0..n {
        let sum = u64::from(*a.get(i).unwrap_or(&0)) + u64::from(*b.get(i).unwrap_or(&0)) + carry;
        out.push((sum % BASE_U64) as u32);
        carry = sum / BASE_U64;
    }
    if carry > 0 {
        out.push(carry as u32);
    }
    trim(&mut out);
    out
}

/// Assumes `a >= b`.
pub(super) fn sub_mag(a: &[u32], b: &[u32]) -> Vec<u32> {
    let mut out = Vec::with_capacity(a.len());
    let mut borrow = 0i64;
    for (i, &ai) in a.iter().enumerate() {
        let diff = i64::from(ai) - i64::from(*b.get(i).unwrap_or(&0)) - borrow;
        if diff < 0 {
            out.push((diff + BASE_U64 as i64) as u32);
            borrow = 1;
        } else {
            out.push(diff as u32);
            borrow = 0;
        }
    }
    trim(&mut out);
    out
}

pub(super) fn mul_mag(a: &[u32], b: &[u32]) -> Vec<u32> {
    if a.is_empty() || b.is_empty() {
        return Vec::new();
    }
    let mut out = vec![0u32; a.len() + b.len()];
    for (i, &ai) in a.iter().enumerate() {
        let mut carry = 0u64;
        for (j, &bj) in b.iter().enumerate() {
            let cur = u64::from(out[i + j]) + u64::from(ai) * u64::from(bj) + carry;
            out[i + j] = (cur % BASE_U64) as u32;
            carry = cur / BASE_U64;
        }
        let mut k = i + b.len();
        while carry > 0 {
            let cur = u64::from(out[k]) + carry;
            out[k] = (cur % BASE_U64) as u32;
            carry = cur / BASE_U64;
            k += 1;
        }
    }
    trim(&mut out);
    out
}

pub(super) fn mul_u32(a: &[u32], m: u32) -> Vec<u32> {
    if m == 0 || a.is_empty() {
        return Vec::new();
    }
    if m == 1 {
        return a.to_vec();
    }
    let mut out = Vec::with_capacity(a.len() + 1);
    let mut carry = 0u64;
    for &ai in a {
        let cur = u64::from(ai) * u64::from(m) + carry;
        out.push((cur % BASE_U64) as u32);
        carry = cur / BASE_U64;
    }
    if carry > 0 {
        out.push(carry as u32);
    }
    trim(&mut out);
    out
}

pub(super) fn pow10_mag(exp: usize) -> Vec<u32> {
    let limbs = exp / BASE_DIGITS;
    let rem = exp % BASE_DIGITS;
    let mut out = vec![0u32; limbs + 1];
    out[limbs] = 10u32.pow(rem as u32);
    out
}

pub(super) fn scale_up_digits_checked(
    mag: &[u32],
    digits: usize,
) -> Result<Vec<u32>, DecimalError> {
    if digits == 0 || mag.is_empty() {
        return Ok(mag.to_vec());
    }
    let added_limbs = digits / BASE_DIGITS + 1;
    let total_limbs = mag
        .len()
        .checked_add(added_limbs)
        .ok_or(DecimalError::Overflow)?;
    if total_limbs > MAX_LIMBS + 1 {
        return Err(DecimalError::Overflow);
    }
    let p = pow10_mag(digits);
    let out = mul_mag(mag, &p);
    if out.len() > MAX_LIMBS {
        return Err(DecimalError::Overflow);
    }
    Ok(out)
}

pub(super) fn digits_str(mag: &[u32]) -> String {
    if mag.is_empty() {
        return "0".into();
    }
    let mut s = mag.last().unwrap().to_string();
    for &limb in mag.iter().rev().skip(1) {
        s.push_str(&format!("{limb:09}"));
    }
    s
}

pub(super) fn parse_digits(digits: &str) -> Vec<u32> {
    let trimmed = digits.trim_start_matches('0');
    if trimmed.is_empty() {
        return Vec::new();
    }
    let bytes = trimmed.as_bytes();
    let mut out = Vec::with_capacity(bytes.len().div_ceil(BASE_DIGITS));
    let mut end = bytes.len();
    while end > 0 {
        let start = end.saturating_sub(BASE_DIGITS);
        let chunk = std::str::from_utf8(&bytes[start..end]).unwrap();
        out.push(chunk.parse::<u32>().unwrap());
        end = start;
    }
    trim(&mut out);
    out
}

/// Long division of integer `num / den` returning `(quotient, remainder)`.
pub(super) fn divmod_mag(num: &[u32], den: &[u32]) -> (Vec<u32>, Vec<u32>) {
    if cmp_mag(num, den) == Ordering::Less {
        return (Vec::new(), num.to_vec());
    }
    let ds = digits_str(den);
    let ns = digits_str(num);
    let d_mag = parse_digits(&ds);
    let mut rem: Vec<u32> = Vec::new();
    let mut q_digits = String::with_capacity(ns.len());
    for b in ns.bytes() {
        rem = mul_u32(&rem, 10);
        if b != b'0' {
            rem = add_mag(&rem, &[u32::from(b - b'0')]);
        }
        if cmp_mag(&rem, &d_mag) == Ordering::Less {
            if !q_digits.is_empty() {
                q_digits.push('0');
            }
            continue;
        }
        // Binary search single decimal digit 1..=9.
        let (mut lo, mut hi, mut best) = (1u32, 9u32, 0u32);
        while lo <= hi {
            let mid = (lo + hi) / 2;
            let prod = mul_u32(&d_mag, mid);
            if cmp_mag(&prod, &rem) != Ordering::Greater {
                best = mid;
                lo = mid + 1;
            } else {
                hi = mid - 1;
            }
        }
        if best > 0 {
            let prod = mul_u32(&d_mag, best);
            rem = sub_mag(&rem, &prod);
        }
        q_digits.push((b'0' + best as u8) as char);
    }
    (parse_digits(&q_digits), rem)
}

pub(super) fn round_digits_half_up(digits: &str, drop_count: usize) -> (String, bool) {
    if drop_count == 0 || digits == "0" {
        return (digits.to_owned(), false);
    }
    if drop_count >= digits.len() {
        if drop_count == digits.len() && digits.as_bytes()[0] >= b'5' {
            return ("1".into(), true);
        }
        return ("0".into(), false);
    }
    let split = digits.len() - drop_count;
    let round_up = digits.as_bytes()[split] >= b'5';
    let mut kept = digits.as_bytes()[..split].to_vec();
    let mut carry = round_up;
    for ch in kept.iter_mut().rev() {
        if !carry {
            break;
        }
        if *ch == b'9' {
            *ch = b'0';
        } else {
            *ch += 1;
            carry = false;
        }
    }
    let mut out = String::new();
    if carry {
        out.push('1');
    }
    out.push_str(std::str::from_utf8(&kept).unwrap());
    let trimmed = out.trim_start_matches('0');
    if trimmed.is_empty() {
        ("0".into(), round_up)
    } else {
        (trimmed.to_owned(), round_up)
    }
}

pub(super) fn round_digits_by_mode(ds: &str, drop: usize, mode: i8) -> String {
    if mode == 0 {
        return round_digits_half_up(ds, drop).0;
    }
    if mode < 0 {
        return if drop >= ds.len() {
            "0".into()
        } else {
            ds[..ds.len() - drop].to_owned()
        };
    }
    let (kept, dropped) = if drop >= ds.len() {
        ("0", ds)
    } else {
        ds.split_at(ds.len() - drop)
    };
    if !dropped.bytes().any(|b| b != b'0') {
        kept.to_owned()
    } else {
        digits_str(&add_mag(&parse_digits(kept), &[1]))
    }
}

pub(super) fn cmp_pos_parts(a_mag: &[u32], a_scale: i32, b_mag: &[u32], b_scale: i32) -> Ordering {
    let a_digits = digit_len(a_mag) as i64;
    let b_digits = digit_len(b_mag) as i64;
    let a_order = a_digits - i64::from(a_scale);
    let b_order = b_digits - i64::from(b_scale);
    a_order.cmp(&b_order).then_with(|| {
        let sa = digits_str(a_mag);
        let sb = digits_str(b_mag);
        let ba = sa.as_bytes();
        let bb = sb.as_bytes();
        let len = ba.len().max(bb.len());
        for i in 0..len {
            let ca = *ba.get(i).unwrap_or(&b'0');
            let cb = *bb.get(i).unwrap_or(&b'0');
            match ca.cmp(&cb) {
                Ordering::Equal => continue,
                ord => return ord,
            }
        }
        Ordering::Equal
    })
}

#[allow(dead_code)]
fn _check_base() -> u32 {
    BASE
}
