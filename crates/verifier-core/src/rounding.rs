//! Exact rounding (`ROUND_HALF_UP` / `HALF_EVEN`), preimages, and Policies A/B.

use num_bigint::BigInt;
use num_integer::Integer;
use num_rational::BigRational;
use num_traits::{One, Signed};
use serde::{Deserialize, Serialize};

use crate::interval::RatInterval;
use crate::rational::ExactRat;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RoundingMode {
    HalfUp,
    HalfEven,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub enum SumPolicy {
    #[serde(rename = "A")]
    PolicyA,
    #[serde(rename = "B")]
    PolicyB,
}

/// Half-ulp step `h_d = 1 / (2 * 10^d)`.
pub fn half_ulp(decimals: u32) -> ExactRat {
    ExactRat::inv_pow10(decimals)
        .checked_div_ref(&ExactRat::from_i128(2))
        .expect("divisor 2 is non-zero")
}

/// One ulp step `10^-d`.
pub fn one_ulp(decimals: u32) -> ExactRat {
    ExactRat::inv_pow10(decimals)
}

/// Exact rounding of `value` to `decimals` fractional digits under `mode`.
pub fn round_exact(value: &ExactRat, decimals: u32, mode: RoundingMode) -> ExactRat {
    if let ExactRat::Fast(n, d) = value
        && *n != i128::MIN
        && let Some(scale) = ExactRat::pow10_i128(decimals)
    {
        let neg = *n < 0;
        let mag_n = n.unsigned_abs();
        let mag_d = *d as u128;
        let scale_u = scale as u128;
        if let Some(scaled_n) = mag_n.checked_mul(scale_u) {
            let quot = scaled_n / mag_d;
            let rem = scaled_n % mag_d;
            let round_up = match rem.checked_mul(2).map(|two_r| two_r.cmp(&mag_d)) {
                Some(std::cmp::Ordering::Greater) => true,
                Some(std::cmp::Ordering::Less) => false,
                Some(std::cmp::Ordering::Equal) => match mode {
                    RoundingMode::HalfUp => true,
                    RoundingMode::HalfEven => quot % 2 == 1,
                },
                None => {
                    (rem > mag_d / 2)
                        || (mag_d.is_multiple_of(2)
                            && rem == mag_d / 2
                            && matches!(mode, RoundingMode::HalfUp))
                }
            };
            let rounded_mag = if round_up { quot + 1 } else { quot };
            if let Ok(signed_mag) = i128::try_from(rounded_mag) {
                let signed = if neg { -signed_mag } else { signed_mag };
                return ExactRat::from_ratio(signed, scale).expect("scale > 0");
            }
        }
    }
    let scale = ExactRat::pow10_big(decimals);
    let scaled = value.to_big() * BigRational::from_integer(scale.clone());
    let neg = scaled.is_negative();
    let mag = scaled.abs();
    let (quot, rem) = mag.numer().div_rem(mag.denom());
    let two_rem = &rem * BigInt::from(2_u8);
    let round_up = match two_rem.cmp(mag.denom()) {
        std::cmp::Ordering::Greater => true,
        std::cmp::Ordering::Less => false,
        std::cmp::Ordering::Equal => match mode {
            RoundingMode::HalfUp => true,
            RoundingMode::HalfEven => quot.is_odd(),
        },
    };
    let rounded_mag = if round_up { quot + BigInt::one() } else { quot };
    let signed = if neg { -rounded_mag } else { rounded_mag };
    ExactRat::from_big(BigRational::new(signed, scale))
}

/// Exact preimage interval `{x in Q : round(x, decimals, mode) == target}`.
pub fn preimage(target: &ExactRat, decimals: u32, mode: RoundingMode) -> RatInterval {
    let h = half_ulp(decimals);
    let lo = target - &h;
    let hi = target + &h;
    match mode {
        RoundingMode::HalfUp => {
            if target.is_zero() {
                RatInterval {
                    lo: Some(lo),
                    hi: Some(hi),
                    lo_inc: false,
                    hi_inc: false,
                }
            } else {
                RatInterval {
                    lo: Some(lo),
                    hi: Some(hi),
                    lo_inc: true,
                    hi_inc: false,
                }
            }
        }
        RoundingMode::HalfEven => {
            let is_even = if let ExactRat::Fast(n, d) = target
                && let Some(scale) = ExactRat::pow10_i128(decimals)
                && let Some(sn) = n.checked_mul(scale)
                && sn % d == 0
            {
                (sn / d) % 2 == 0
            } else {
                let scale_big = ExactRat::pow10_big(decimals);
                let scaled = target.to_big() * BigRational::from_integer(scale_big);
                scaled.is_integer() && scaled.to_integer().is_even()
            };
            RatInterval {
                lo: Some(lo),
                hi: Some(hi),
                lo_inc: is_even,
                hi_inc: is_even,
            }
        }
    }
}

/// Policy A sum tolerance: `0` for `scale_unit == 1`, else `scale_unit / (2 * 10^decimals)` (e.g. `5.00` for `1000, d=2`).
pub fn policy_a_tolerance(decimals: u32, scale_unit: u64) -> ExactRat {
    if scale_unit <= 1 {
        return ExactRat::zero();
    }
    let scale_r = ExactRat::from_i128(i128::from(scale_unit));
    &scale_r * &half_ulp(decimals)
}

/// Policy B sum tolerance:
/// - non-negative `HalfUp`: `floor(N / 2) * 10^-d`
/// - negative terms or `HalfEven`: `ceil(N / 2) * 10^-d`
///
/// Plus any `scale_unit` half-ulp contribution when `scale_unit > 1`.
pub fn policy_b_tolerance(
    term_count: usize,
    decimals: u32,
    mode: RoundingMode,
    has_negative: bool,
    scale_unit: u64,
) -> ExactRat {
    let n = term_count as i128;
    let factor = if has_negative || mode == RoundingMode::HalfEven {
        (n + 1) / 2
    } else {
        n / 2
    };
    let base = &ExactRat::from_i128(factor) * &one_ulp(decimals);
    let scale_tol = policy_a_tolerance(decimals, scale_unit);
    &base + &scale_tol
}
