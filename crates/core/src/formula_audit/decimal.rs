//! Exact decimal arithmetic with `prec = 256` and `ROUND_HALF_UP` (zero `f64`).

use std::cmp::Ordering;
use std::fmt;

pub const DECIMAL_PREC: usize = 256;
pub const MAX_SCALE: i32 = 10_000;
pub const MAX_LIMBS: usize = 512;
pub const MAX_EXP: i32 = 1_000;
const MAX_PARSE_EXP: u32 = 1_024;
const BASE: u32 = 1_000_000_000;
const BASE_U64: u64 = 1_000_000_000;
const BASE_DIGITS: usize = 9;

/// Exact base-10 decimal represented as `(-1)^neg * mag * 10^(-scale)`.
/// `mag` is little-endian in base `10^9` with no trailing zero limbs.
#[derive(Clone, Debug)]
pub struct Decimal256 {
    neg: bool,
    mag: Vec<u32>,
    scale: i32,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum DecimalError {
    ParseError(String),
    DivisionByZero,
    ExponentOutOfRange,
    Overflow,
}

impl fmt::Display for DecimalError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::ParseError(s) => write!(f, "invalid decimal: {s}"),
            Self::DivisionByZero => write!(f, "#DIV/0!"),
            Self::ExponentOutOfRange => write!(f, "#NUM!"),
            Self::Overflow => write!(f, "#NUM!"),
        }
    }
}

impl std::error::Error for DecimalError {}

fn trim(mag: &mut Vec<u32>) {
    while mag.last() == Some(&0) {
        mag.pop();
    }
}

fn decimal_digits_u32(mut v: u32) -> usize {
    let mut n = 1usize;
    while v >= 10 {
        v /= 10;
        n += 1;
    }
    n
}

fn digit_len(mag: &[u32]) -> usize {
    match mag.last() {
        None => 0,
        Some(&top) => (mag.len() - 1) * BASE_DIGITS + decimal_digits_u32(top),
    }
}

fn cmp_mag(a: &[u32], b: &[u32]) -> Ordering {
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

fn cmp_pos_decimal(a: &Decimal256, b: &Decimal256) -> Ordering {
    let a_digits = digit_len(&a.mag) as i64;
    let b_digits = digit_len(&b.mag) as i64;
    let a_order = a_digits - i64::from(a.scale);
    let b_order = b_digits - i64::from(b.scale);
    a_order.cmp(&b_order).then_with(|| {
        let sa = digits_str(&a.mag);
        let sb = digits_str(&b.mag);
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

fn add_mag(a: &[u32], b: &[u32]) -> Vec<u32> {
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
fn sub_mag(a: &[u32], b: &[u32]) -> Vec<u32> {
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

fn mul_mag(a: &[u32], b: &[u32]) -> Vec<u32> {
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

fn mul_u32(a: &[u32], m: u32) -> Vec<u32> {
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

fn pow10_mag(exp: usize) -> Vec<u32> {
    let limbs = exp / BASE_DIGITS;
    let rem = exp % BASE_DIGITS;
    let mut out = vec![0u32; limbs + 1];
    out[limbs] = 10u32.pow(rem as u32);
    out
}

fn scale_up_digits_checked(mag: &[u32], digits: usize) -> Result<Vec<u32>, DecimalError> {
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

fn digits_str(mag: &[u32]) -> String {
    if mag.is_empty() {
        return "0".into();
    }
    let mut s = mag.last().unwrap().to_string();
    for &limb in mag.iter().rev().skip(1) {
        s.push_str(&format!("{limb:09}"));
    }
    s
}

fn parse_digits(digits: &str) -> Vec<u32> {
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
fn divmod_mag(num: &[u32], den: &[u32]) -> (Vec<u32>, Vec<u32>) {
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

fn round_digits_half_up(digits: &str, drop_count: usize) -> (String, bool) {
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

impl Decimal256 {
    pub fn zero() -> Self {
        Self {
            neg: false,
            mag: Vec::new(),
            scale: 0,
        }
    }

    pub fn from_i64(v: i64) -> Self {
        if v == 0 {
            return Self::zero();
        }
        let neg = v < 0;
        let abs = v.unsigned_abs();
        let mut mag = Vec::new();
        let mut rem = abs;
        while rem > 0 {
            mag.push((rem % BASE_U64) as u32);
            rem /= BASE_U64;
        }
        Self { neg, mag, scale: 0 }
    }

    pub fn is_zero(&self) -> bool {
        self.mag.is_empty()
    }

    fn finish_checked(self) -> Result<Self, DecimalError> {
        let norm = self.normalize();
        if norm.is_zero() {
            return Ok(norm);
        }
        if norm.mag.len() > MAX_LIMBS || !(-MAX_SCALE..=MAX_SCALE).contains(&norm.scale) {
            return Err(DecimalError::Overflow);
        }
        Ok(norm)
    }

    pub fn parse(raw: &str) -> Result<Self, DecimalError> {
        let s = raw.trim();
        if s.is_empty() || s.len() > 1024 {
            return Err(DecimalError::ParseError(raw.to_owned()));
        }
        let (neg, body) = if let Some(r) = s.strip_prefix('-') {
            (true, r)
        } else if let Some(r) = s.strip_prefix('+') {
            (false, r)
        } else {
            (false, s)
        };
        let (mantissa, exp) = match body.split_once(['e', 'E']) {
            Some((m, e)) => {
                let ev: i32 = e
                    .parse()
                    .map_err(|_| DecimalError::ParseError(raw.to_owned()))?;
                if ev.unsigned_abs() > MAX_PARSE_EXP {
                    return Err(DecimalError::Overflow);
                }
                (m, ev)
            }
            None => (body, 0i32),
        };
        let (int_p, frac_p) = match mantissa.split_once('.') {
            Some((i, f)) => (i, f),
            None => (mantissa, ""),
        };
        if (int_p.is_empty() && frac_p.is_empty())
            || !int_p.bytes().all(|b| b.is_ascii_digit())
            || !frac_p.bytes().all(|b| b.is_ascii_digit())
        {
            return Err(DecimalError::ParseError(raw.to_owned()));
        }
        let mut combined = String::with_capacity(int_p.len() + frac_p.len());
        combined.push_str(int_p);
        combined.push_str(frac_p);
        let mag = parse_digits(&combined);
        if mag.is_empty() {
            return Ok(Self::zero());
        }
        let scale = frac_p
            .len()
            .try_into()
            .ok()
            .and_then(|fl: i32| fl.checked_sub(exp))
            .ok_or(DecimalError::Overflow)?;
        Self { neg, mag, scale }.finish_checked()
    }

    pub fn normalize(mut self) -> Self {
        trim(&mut self.mag);
        if self.mag.is_empty() {
            return Self::zero();
        }
        while self.scale > 0 && self.mag[0].is_multiple_of(10) {
            let mut rem = 0u64;
            for limb in self.mag.iter_mut().rev() {
                let cur = rem * BASE_U64 + u64::from(*limb);
                *limb = (cur / 10) as u32;
                rem = cur % 10;
            }
            trim(&mut self.mag);
            self.scale -= 1;
        }
        self
    }

    pub fn abs(&self) -> Self {
        let mut c = self.clone();
        c.neg = false;
        c
    }

    pub fn neg(&self) -> Self {
        if self.is_zero() {
            return Self::zero();
        }
        let mut c = self.clone();
        c.neg = !c.neg;
        c
    }

    fn align(a: &Self, b: &Self) -> Result<(Vec<u32>, Vec<u32>, i32), DecimalError> {
        if a.scale == b.scale {
            Ok((a.mag.clone(), b.mag.clone(), a.scale))
        } else if a.scale > b.scale {
            let diff_i32 = a.scale.checked_sub(b.scale).ok_or(DecimalError::Overflow)?;
            let diff = usize::try_from(diff_i32).map_err(|_| DecimalError::Overflow)?;
            Ok((
                a.mag.clone(),
                scale_up_digits_checked(&b.mag, diff)?,
                a.scale,
            ))
        } else {
            let diff_i32 = b.scale.checked_sub(a.scale).ok_or(DecimalError::Overflow)?;
            let diff = usize::try_from(diff_i32).map_err(|_| DecimalError::Overflow)?;
            Ok((
                scale_up_digits_checked(&a.mag, diff)?,
                b.mag.clone(),
                b.scale,
            ))
        }
    }

    pub fn add(&self, other: &Self) -> Result<Self, DecimalError> {
        if self.is_zero() {
            return Ok(other.clone());
        }
        if other.is_zero() {
            return Ok(self.clone());
        }
        let (a, b, scale) = Self::align(self, other)?;
        let (neg, mag) = if self.neg == other.neg {
            (self.neg, add_mag(&a, &b))
        } else {
            match cmp_mag(&a, &b) {
                Ordering::Equal => return Ok(Self::zero()),
                Ordering::Greater => (self.neg, sub_mag(&a, &b)),
                Ordering::Less => (other.neg, sub_mag(&b, &a)),
            }
        };
        Self { neg, mag, scale }.finish_checked()
    }

    pub fn sub(&self, other: &Self) -> Result<Self, DecimalError> {
        self.add(&other.neg())
    }

    pub fn mul(&self, other: &Self) -> Result<Self, DecimalError> {
        if self.is_zero() || other.is_zero() {
            return Ok(Self::zero());
        }
        let est_limbs = self
            .mag
            .len()
            .checked_add(other.mag.len())
            .ok_or(DecimalError::Overflow)?;
        if est_limbs > MAX_LIMBS + 1 {
            return Err(DecimalError::Overflow);
        }
        let scale = self
            .scale
            .checked_add(other.scale)
            .ok_or(DecimalError::Overflow)?;
        let max_pre_norm_scale = MAX_SCALE.saturating_add((MAX_LIMBS * BASE_DIGITS) as i32);
        if scale < -MAX_SCALE || scale > max_pre_norm_scale {
            return Err(DecimalError::Overflow);
        }
        Self {
            neg: self.neg ^ other.neg,
            mag: mul_mag(&self.mag, &other.mag),
            scale,
        }
        .finish_checked()
    }

    /// Exact decimal division rounded to `DECIMAL_PREC` (256) significant digits with `ROUND_HALF_UP`.
    pub fn div(&self, other: &Self) -> Result<Self, DecimalError> {
        if other.is_zero() {
            return Err(DecimalError::DivisionByZero);
        }
        if self.is_zero() {
            return Ok(Self::zero());
        }
        let a_str = digits_str(&self.mag);
        let b_str = digits_str(&other.mag);
        let shift = (DECIMAL_PREC + 2 + b_str.len()).saturating_sub(a_str.len());
        let num = scale_up_digits_checked(&self.mag, shift)?;
        let (q, rem) = divmod_mag(&num, &other.mag);
        let mut q_str = digits_str(&q);
        let shift_i32 = i32::try_from(shift).map_err(|_| DecimalError::Overflow)?;
        let mut out_scale = self
            .scale
            .checked_sub(other.scale)
            .and_then(|s| s.checked_add(shift_i32))
            .ok_or(DecimalError::Overflow)?;
        if q_str.len() > DECIMAL_PREC {
            let drop = q_str.len() - DECIMAL_PREC;
            let drop_i32 = i32::try_from(drop).map_err(|_| DecimalError::Overflow)?;
            let (rounded, _) = round_digits_half_up(&q_str, drop);
            q_str = rounded;
            out_scale = out_scale
                .checked_sub(drop_i32)
                .ok_or(DecimalError::Overflow)?;
        } else if !rem.is_empty() && q_str.len() == DECIMAL_PREC {
            // Tie-break exact half: 2 * rem >= den
            let twice = mul_u32(&rem, 2);
            if cmp_mag(&twice, &other.mag) != Ordering::Less {
                let inc = add_mag(&q, &[1]);
                q_str = digits_str(&inc);
            }
        }
        Self {
            neg: self.neg ^ other.neg,
            mag: parse_digits(&q_str),
            scale: out_scale,
        }
        .finish_checked()
    }

    pub fn pow_int(&self, exp: i32) -> Result<Self, DecimalError> {
        if exp.unsigned_abs() > MAX_EXP as u32 {
            return Err(DecimalError::ExponentOutOfRange);
        }
        if exp == 0 {
            return Ok(Self::from_i64(1));
        }
        let mut base = self.clone();
        let mut e = exp.unsigned_abs();
        let mut acc = Self::from_i64(1);
        while e > 0 {
            if e & 1 == 1 {
                acc = acc.mul(&base)?;
            }
            e >>= 1;
            if e > 0 {
                base = base.mul(&base)?;
            }
        }
        if exp < 0 {
            Self::from_i64(1).div(&acc)
        } else {
            Ok(acc)
        }
    }

    pub fn round_half_up(&self, places: i32) -> Result<Self, DecimalError> {
        self.round_mode(places, 0)
    }

    pub fn round_up_from_zero(&self, places: i32) -> Result<Self, DecimalError> {
        self.round_mode(places, 1)
    }

    pub fn round_down_to_zero(&self, places: i32) -> Result<Self, DecimalError> {
        self.round_mode(places, -1)
    }

    pub fn trunc(&self, places: i32) -> Result<Self, DecimalError> {
        self.round_down_to_zero(places)
    }

    /// Excel `INT`: round down toward negative infinity.
    pub fn floor_int(&self) -> Result<Self, DecimalError> {
        let t = self.round_down_to_zero(0)?;
        if self.neg && self != &t {
            t.sub(&Self::from_i64(1))
        } else {
            Ok(t)
        }
    }

    fn round_mode(&self, places: i32, mode: i8) -> Result<Self, DecimalError> {
        if self.is_zero() || self.scale <= places {
            return Ok(self.clone());
        }
        if !(-MAX_SCALE..=MAX_SCALE).contains(&places) {
            return Err(DecimalError::Overflow);
        }
        let drop_i32 = self
            .scale
            .checked_sub(places)
            .ok_or(DecimalError::Overflow)?;
        let drop = usize::try_from(drop_i32).map_err(|_| DecimalError::Overflow)?;
        let ds = digits_str(&self.mag);
        let new_digits = if mode == 0 {
            round_digits_half_up(&ds, drop).0
        } else if mode < 0 {
            // Truncate toward zero
            if drop >= ds.len() {
                "0".into()
            } else {
                ds[..ds.len() - drop].to_owned()
            }
        } else {
            // Round away from zero if any dropped digit is non-zero
            let (kept, dropped) = if drop >= ds.len() {
                ("0", ds.as_str())
            } else {
                ds.split_at(ds.len() - drop)
            };
            let any_nz = dropped.bytes().any(|b| b != b'0');
            if !any_nz {
                kept.to_owned()
            } else {
                let inc = add_mag(&parse_digits(kept), &[1]);
                digits_str(&inc)
            }
        };
        let mag = parse_digits(&new_digits);
        if mag.is_empty() {
            return Ok(Self::zero());
        }
        Self {
            neg: self.neg,
            mag,
            scale: places,
        }
        .finish_checked()
    }

    pub fn to_canonical_string(&self) -> String {
        let norm = self.clone().normalize();
        if norm.is_zero() {
            return "0".into();
        }
        let ds = digits_str(&norm.mag);
        let mut out = String::new();
        if norm.neg {
            out.push('-');
        }
        if norm.scale <= 0 {
            out.push_str(&ds);
            let zeros = norm.scale.unsigned_abs().min(MAX_SCALE as u32) as usize;
            for _ in 0..zeros {
                out.push('0');
            }
        } else {
            let sc = (norm.scale as usize).min(MAX_SCALE as usize);
            if ds.len() <= sc {
                out.push_str("0.");
                for _ in 0..(sc - ds.len()) {
                    out.push('0');
                }
                out.push_str(&ds);
            } else {
                let split = ds.len() - sc;
                out.push_str(&ds[..split]);
                out.push('.');
                out.push_str(&ds[split..]);
            }
        }
        out
    }

    pub fn to_i64_trunc(&self) -> Option<i64> {
        let t = self.trunc(0).ok()?.to_canonical_string();
        t.parse::<i64>().ok()
    }
}

impl fmt::Display for Decimal256 {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.to_canonical_string())
    }
}

impl PartialEq for Decimal256 {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Eq for Decimal256 {}

impl PartialOrd for Decimal256 {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Decimal256 {
    fn cmp(&self, other: &Self) -> Ordering {
        if self.is_zero() && other.is_zero() {
            return Ordering::Equal;
        }
        if self.is_zero() {
            return if other.neg {
                Ordering::Greater
            } else {
                Ordering::Less
            };
        }
        if other.is_zero() {
            return if self.neg {
                Ordering::Less
            } else {
                Ordering::Greater
            };
        }
        match (self.neg, other.neg) {
            (true, false) => Ordering::Less,
            (false, true) => Ordering::Greater,
            (false, false) => cmp_pos_decimal(self, other),
            (true, true) => cmp_pos_decimal(other, self),
        }
    }
}

#[allow(dead_code)]
fn _check_base() -> u32 {
    BASE
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decimal_bounds_reject_pow_bomb_and_extreme_scale_without_panic() {
        let huge = Decimal256::parse("1e1000").unwrap();
        assert_eq!(huge.pow_int(1000), Err(DecimalError::Overflow));
        assert_eq!(
            huge.pow_int(i32::MIN),
            Err(DecimalError::ExponentOutOfRange)
        );
        assert_eq!(
            Decimal256::parse("1e-2147483648"),
            Err(DecimalError::Overflow)
        );

        // Extreme scale difference in add returns Overflow cleanly.
        let big = Decimal256::parse("1e1000").unwrap().pow_int(5).unwrap();
        let tiny = Decimal256::parse("1e-1000").unwrap().pow_int(5).unwrap();
        assert_eq!(big.add(&tiny), Err(DecimalError::Overflow));
        // Comparison works in O(1) without aligning huge scale differences.
        assert!(big > tiny);
        assert!(tiny < big);

        // Rounding with extreme places returns Overflow cleanly instead of i32 underflow panic.
        let one_tenth = Decimal256::parse("0.1").unwrap();
        assert_eq!(
            one_tenth.round_half_up(i32::MIN),
            Err(DecimalError::Overflow)
        );
    }
}
