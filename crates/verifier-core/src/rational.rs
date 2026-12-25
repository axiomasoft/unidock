//! Exact rational arithmetic with `i128` fast path and automatic `BigRational` fallback.

use std::cmp::Ordering;
use std::fmt;
use std::ops::{Add, Div, Mul, Neg, Sub};

use anyhow::{Result, bail};
use num_bigint::BigInt;
use num_integer::Integer;
use num_rational::BigRational;
use num_traits::{One, Signed, ToPrimitive, Zero};

/// Maximum safe magnitude for `int64` CP-SAT solvers (`10^15`).
pub const INT64_SAFE_LIMIT: i128 = 1_000_000_000_000_000;

/// Exact rational number stored in reduced form with strictly positive denominator.
#[derive(Clone, Debug)]
pub enum ExactRat {
    Fast(i128, i128),
    Big(BigRational),
}

impl ExactRat {
    #[inline]
    pub const fn zero() -> Self {
        Self::Fast(0, 1)
    }

    #[inline]
    pub const fn one() -> Self {
        Self::Fast(1, 1)
    }

    #[inline]
    pub fn from_i128(value: i128) -> Self {
        Self::Fast(value, 1)
    }

    #[inline]
    pub fn from_i64(value: i64) -> Self {
        Self::Fast(i128::from(value), 1)
    }

    pub fn from_ratio(num: i128, den: i128) -> Result<Self> {
        if den == 0 {
            bail!("division by zero in rational construction");
        }
        Ok(Self::norm_fast(num, den))
    }

    pub fn from_big(value: BigRational) -> Self {
        if let (Some(n), Some(d)) = (value.numer().to_i128(), value.denom().to_i128())
            && d > 0
            && n != i128::MIN
        {
            return Self::Fast(n, d);
        }
        Self::Big(value)
    }

    #[inline]
    fn gcd_u128(mut a: u128, mut b: u128) -> u128 {
        while b != 0 {
            let r = a % b;
            a = b;
            b = r;
        }
        a
    }

    #[inline]
    fn norm_fast(num: i128, den: i128) -> Self {
        debug_assert!(den != 0);
        if num == 0 {
            return Self::Fast(0, 1);
        }
        if num == i128::MIN || den == i128::MIN {
            return Self::from_big(BigRational::new(BigInt::from(num), BigInt::from(den)));
        }
        let (n, d) = if den < 0 { (-num, -den) } else { (num, den) };
        let g = Self::gcd_u128(n.unsigned_abs(), d.unsigned_abs()) as i128;
        Self::Fast(n / g, d / g)
    }

    pub fn to_big(&self) -> BigRational {
        match self {
            Self::Fast(n, d) => BigRational::new(BigInt::from(*n), BigInt::from(*d)),
            Self::Big(b) => b.clone(),
        }
    }

    pub fn pow10_i128(exp: u32) -> Option<i128> {
        10_i128.checked_pow(exp)
    }

    pub fn pow10_big(exp: u32) -> BigInt {
        BigInt::from(10_u8).pow(exp)
    }

    pub fn pow10_rat(exp: u32) -> Self {
        match Self::pow10_i128(exp) {
            Some(v) => Self::Fast(v, 1),
            None => Self::Big(BigRational::from_integer(Self::pow10_big(exp))),
        }
    }

    pub fn inv_pow10(exp: u32) -> Self {
        match Self::pow10_i128(exp) {
            Some(v) => Self::Fast(1, v),
            None => Self::Big(BigRational::new(BigInt::one(), Self::pow10_big(exp))),
        }
    }

    /// Parse exact decimal string (optional leading `-` / `+`, integer or fractional).
    pub fn parse_decimal(raw: &str) -> Result<Self> {
        let s = raw.trim();
        if s.is_empty() {
            bail!("empty decimal string");
        }
        let (neg, body) = if let Some(rest) = s.strip_prefix('-') {
            (true, rest)
        } else if let Some(rest) = s.strip_prefix('+') {
            (false, rest)
        } else {
            (false, s)
        };
        if body.is_empty() {
            bail!("invalid decimal string: {raw}");
        }
        let (int_part, frac_part) = match body.split_once('.') {
            Some((a, b)) => {
                if a.is_empty() || b.is_empty() || b.contains('.') {
                    bail!("invalid decimal string: {raw}");
                }
                (a, b)
            }
            None => (body, ""),
        };
        if !int_part.bytes().all(|c| c.is_ascii_digit())
            || !frac_part.bytes().all(|c| c.is_ascii_digit())
        {
            bail!("non-digit in decimal string: {raw}");
        }
        let digits = format!("{int_part}{frac_part}");
        let trimmed = digits.trim_start_matches('0');
        if trimmed.is_empty() {
            return Ok(Self::zero());
        }
        let scale =
            u32::try_from(frac_part.len()).map_err(|_| anyhow::anyhow!("scale overflow"))?;
        if let (Ok(mut mag), Some(den)) = (trimmed.parse::<i128>(), Self::pow10_i128(scale)) {
            if neg {
                mag = -mag;
            }
            return Ok(Self::norm_fast(mag, den));
        }
        let mut num = trimmed
            .parse::<BigInt>()
            .map_err(|_| anyhow::anyhow!("invalid big decimal: {raw}"))?;
        if neg {
            num = -num;
        }
        Ok(Self::from_big(BigRational::new(
            num,
            Self::pow10_big(scale),
        )))
    }

    #[inline]
    pub fn is_zero(&self) -> bool {
        match self {
            Self::Fast(n, _) => *n == 0,
            Self::Big(b) => b.is_zero(),
        }
    }

    #[inline]
    pub fn is_negative(&self) -> bool {
        match self {
            Self::Fast(n, _) => *n < 0,
            Self::Big(b) => b.is_negative(),
        }
    }

    #[inline]
    pub fn is_positive(&self) -> bool {
        match self {
            Self::Fast(n, _) => *n > 0,
            Self::Big(b) => b.is_positive(),
        }
    }

    #[inline]
    pub fn abs(&self) -> Self {
        match self {
            Self::Fast(n, d) => {
                if *n == i128::MIN {
                    Self::from_big(self.to_big().abs())
                } else {
                    Self::Fast(n.abs(), *d)
                }
            }
            Self::Big(b) => Self::Big(b.abs()),
        }
    }

    #[inline]
    pub fn is_integer(&self) -> bool {
        match self {
            Self::Fast(_, d) => *d == 1,
            Self::Big(b) => b.is_integer(),
        }
    }

    /// True if scaling by `10^decimals` produces an integer strictly within `[-10^15, 10^15]`.
    pub fn exceeds_int64_safe_limit(&self, decimals: u32) -> bool {
        let scaled = self * &Self::pow10_rat(decimals);
        match scaled.abs() {
            Self::Fast(n, d) => {
                // n / d > INT64_SAFE_LIMIT  <=>  n > INT64_SAFE_LIMIT * d
                match INT64_SAFE_LIMIT.checked_mul(d) {
                    Some(limit) => n > limit,
                    None => n.unsigned_abs() > (INT64_SAFE_LIMIT as u128).saturating_mul(d as u128),
                }
            }
            Self::Big(b) => b > BigRational::from_integer(BigInt::from(INT64_SAFE_LIMIT)),
        }
    }

    /// Return `floor(self)`.
    pub fn floor_big(&self) -> BigInt {
        match self {
            Self::Fast(n, d) => BigInt::from(n.div_euclid(*d)),
            Self::Big(b) => b.floor().to_integer(),
        }
    }

    /// Format as exact fixed-scale decimal if representable cleanly, else fall back to ratio string.
    pub fn to_decimal_string(&self, max_decimals: u32) -> String {
        let big = self.to_big();
        let scale = Self::pow10_big(max_decimals);
        let scaled = &big * BigRational::from_integer(scale.clone());
        if scaled.is_integer() {
            let integer = scaled.to_integer();
            let neg = integer.is_negative();
            let mag = integer.abs().to_string();
            let decimals = max_decimals as usize;
            if decimals == 0 {
                return if neg && mag != "0" {
                    format!("-{mag}")
                } else {
                    mag
                };
            }
            let padded = if mag.len() <= decimals {
                format!("{}{}", "0".repeat(decimals + 1 - mag.len()), mag)
            } else {
                mag
            };
            let split = padded.len() - decimals;
            let whole = &padded[..split];
            let frac = padded[split..].trim_end_matches('0');
            if frac.is_empty() {
                if neg && whole != "0" {
                    format!("-{whole}")
                } else {
                    whole.to_string()
                }
            } else if neg {
                format!("-{whole}.{frac}")
            } else {
                format!("{whole}.{frac}")
            }
        } else {
            // Exact terminating decimal up to 18 digits if denominator divides 10^18, else fixed round display.
            let extra = max_decimals.max(6);
            let scale_extra = Self::pow10_big(extra);
            let scaled_extra = &big * BigRational::from_integer(scale_extra);
            if scaled_extra.is_integer() {
                return self.to_decimal_string(extra);
            }
            let truncated = scaled.numer().div_floor(scaled.denom());
            let mut exact = ExactRat::from_big(BigRational::new(truncated, scale))
                .to_decimal_string(max_decimals);
            if exact == "-0" {
                exact = "0".to_string();
            }
            exact
        }
    }

    pub fn add_ref(&self, rhs: &Self) -> Self {
        if let (Self::Fast(n1, d1), Self::Fast(n2, d2)) = (self, rhs) {
            if *d1 == *d2 {
                if let Some(n) = n1.checked_add(*n2) {
                    return Self::norm_fast(n, *d1);
                }
            } else if let (Some(a), Some(b), Some(d)) = (
                n1.checked_mul(*d2),
                n2.checked_mul(*d1),
                d1.checked_mul(*d2),
            ) && let Some(n) = a.checked_add(b)
            {
                return Self::norm_fast(n, d);
            }
        }
        Self::from_big(self.to_big() + rhs.to_big())
    }

    pub fn sub_ref(&self, rhs: &Self) -> Self {
        if let (Self::Fast(n1, d1), Self::Fast(n2, d2)) = (self, rhs) {
            if *d1 == *d2 {
                if let Some(n) = n1.checked_sub(*n2) {
                    return Self::norm_fast(n, *d1);
                }
            } else if let (Some(a), Some(b), Some(d)) = (
                n1.checked_mul(*d2),
                n2.checked_mul(*d1),
                d1.checked_mul(*d2),
            ) && let Some(n) = a.checked_sub(b)
            {
                return Self::norm_fast(n, d);
            }
        }
        Self::from_big(self.to_big() - rhs.to_big())
    }

    pub fn mul_ref(&self, rhs: &Self) -> Self {
        if let (Self::Fast(n1, d1), Self::Fast(n2, d2)) = (self, rhs) {
            if *n1 == 0 || *n2 == 0 {
                return Self::zero();
            }
            // Cross-cancel before multiplying to maximize i128 headroom.
            if *n1 != i128::MIN && *n2 != i128::MIN {
                let g1 = Self::gcd_u128(n1.unsigned_abs(), d2.unsigned_abs()) as i128;
                let g2 = Self::gcd_u128(n2.unsigned_abs(), d1.unsigned_abs()) as i128;
                if let (Some(n), Some(d)) = (
                    (n1 / g1).checked_mul(n2 / g2),
                    (d1 / g2).checked_mul(d2 / g1),
                ) {
                    return Self::Fast(n, d);
                }
            }
        }
        Self::from_big(self.to_big() * rhs.to_big())
    }

    pub fn checked_div_ref(&self, rhs: &Self) -> Option<Self> {
        if rhs.is_zero() {
            return None;
        }
        if let (Self::Fast(n1, d1), Self::Fast(n2, d2)) = (self, rhs) {
            if *n1 == 0 {
                return Some(Self::zero());
            }
            if *n1 != i128::MIN && *n2 != i128::MIN {
                let g1 = Self::gcd_u128(n1.unsigned_abs(), n2.unsigned_abs()) as i128;
                let g2 = Self::gcd_u128(d1.unsigned_abs(), d2.unsigned_abs()) as i128;
                if let (Some(n), Some(d)) = (
                    (n1 / g1).checked_mul(d2 / g2),
                    (d1 / g2).checked_mul(n2 / g1),
                ) {
                    return Some(Self::norm_fast(n, d));
                }
            }
        }
        Some(Self::from_big(self.to_big() / rhs.to_big()))
    }
}

impl PartialEq for ExactRat {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Eq for ExactRat {}

impl PartialOrd for ExactRat {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for ExactRat {
    fn cmp(&self, other: &Self) -> Ordering {
        if let (Self::Fast(n1, d1), Self::Fast(n2, d2)) = (self, other) {
            if d1 == d2 {
                return n1.cmp(n2);
            }
            if let (Some(lhs), Some(rhs)) = (n1.checked_mul(*d2), n2.checked_mul(*d1)) {
                return lhs.cmp(&rhs);
            }
        }
        self.to_big().cmp(&other.to_big())
    }
}

impl Neg for ExactRat {
    type Output = Self;
    fn neg(self) -> Self {
        match self {
            Self::Fast(n, d) if n != i128::MIN => Self::Fast(-n, d),
            other => Self::from_big(-other.to_big()),
        }
    }
}

impl Neg for &ExactRat {
    type Output = ExactRat;
    fn neg(self) -> ExactRat {
        match self {
            ExactRat::Fast(n, d) if *n != i128::MIN => ExactRat::Fast(-*n, *d),
            other => ExactRat::from_big(-other.to_big()),
        }
    }
}

impl Add for &ExactRat {
    type Output = ExactRat;
    fn add(self, rhs: Self) -> ExactRat {
        self.add_ref(rhs)
    }
}

impl Sub for &ExactRat {
    type Output = ExactRat;
    fn sub(self, rhs: Self) -> ExactRat {
        self.sub_ref(rhs)
    }
}

impl Mul for &ExactRat {
    type Output = ExactRat;
    fn mul(self, rhs: Self) -> ExactRat {
        self.mul_ref(rhs)
    }
}

impl Div for &ExactRat {
    type Output = ExactRat;
    fn div(self, rhs: Self) -> ExactRat {
        self.checked_div_ref(rhs)
            .expect("division by zero in ExactRat")
    }
}

impl fmt::Display for ExactRat {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}", self.to_decimal_string(2))
    }
}
