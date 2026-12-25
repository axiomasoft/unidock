//! Exact rational intervals with open/closed endpoint semantics.

use std::cmp::Ordering;

use crate::rational::ExactRat;

/// Rational interval with optional lower/upper bounds (`None` represents `-inf` / `+inf`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RatInterval {
    pub lo: Option<ExactRat>,
    pub hi: Option<ExactRat>,
    pub lo_inc: bool,
    pub hi_inc: bool,
}

impl RatInterval {
    #[inline]
    pub fn point(v: ExactRat) -> Self {
        Self {
            lo: Some(v.clone()),
            hi: Some(v),
            lo_inc: true,
            hi_inc: true,
        }
    }

    #[inline]
    pub fn closed(lo: ExactRat, hi: ExactRat) -> Self {
        Self {
            lo: Some(lo),
            hi: Some(hi),
            lo_inc: true,
            hi_inc: true,
        }
    }

    #[inline]
    pub fn unbounded() -> Self {
        Self {
            lo: None,
            hi: None,
            lo_inc: false,
            hi_inc: false,
        }
    }

    #[inline]
    pub fn empty() -> Self {
        Self {
            lo: Some(ExactRat::one()),
            hi: Some(ExactRat::zero()),
            lo_inc: true,
            hi_inc: true,
        }
    }

    pub fn is_empty(&self) -> bool {
        if let (Some(lo), Some(hi)) = (&self.lo, &self.hi) {
            match lo.cmp(hi) {
                Ordering::Greater => true,
                Ordering::Equal => !(self.lo_inc && self.hi_inc),
                Ordering::Less => false,
            }
        } else {
            false
        }
    }

    pub fn contains(&self, value: &ExactRat) -> bool {
        if let Some(lo) = &self.lo {
            match value.cmp(lo) {
                Ordering::Less => return false,
                Ordering::Equal if !self.lo_inc => return false,
                _ => {}
            }
        }
        if let Some(hi) = &self.hi {
            match value.cmp(hi) {
                Ordering::Greater => return false,
                Ordering::Equal if !self.hi_inc => return false,
                _ => {}
            }
        }
        true
    }

    pub fn contains_zero(&self) -> bool {
        self.contains(&ExactRat::zero())
    }

    pub fn as_point(&self) -> Option<&ExactRat> {
        if let (Some(lo), Some(hi)) = (&self.lo, &self.hi)
            && self.lo_inc
            && self.hi_inc
            && lo == hi
        {
            return Some(lo);
        }
        None
    }

    pub fn intersect(&self, other: &Self) -> Self {
        if self.is_empty() || other.is_empty() {
            return Self::empty();
        }
        let (lo, lo_inc) = match (&self.lo, &other.lo) {
            (None, None) => (None, false),
            (Some(a), None) => (Some(a.clone()), self.lo_inc),
            (None, Some(b)) => (Some(b.clone()), other.lo_inc),
            (Some(a), Some(b)) => match a.cmp(b) {
                Ordering::Greater => (Some(a.clone()), self.lo_inc),
                Ordering::Less => (Some(b.clone()), other.lo_inc),
                Ordering::Equal => (Some(a.clone()), self.lo_inc && other.lo_inc),
            },
        };
        let (hi, hi_inc) = match (&self.hi, &other.hi) {
            (None, None) => (None, false),
            (Some(a), None) => (Some(a.clone()), self.hi_inc),
            (None, Some(b)) => (Some(b.clone()), other.hi_inc),
            (Some(a), Some(b)) => match a.cmp(b) {
                Ordering::Less => (Some(a.clone()), self.hi_inc),
                Ordering::Greater => (Some(b.clone()), other.hi_inc),
                Ordering::Equal => (Some(a.clone()), self.hi_inc && other.hi_inc),
            },
        };
        Self {
            lo,
            hi,
            lo_inc,
            hi_inc,
        }
    }

    pub fn add(&self, other: &Self) -> Self {
        if self.is_empty() || other.is_empty() {
            return Self::empty();
        }
        let (lo, lo_inc) = match (&self.lo, &other.lo) {
            (Some(a), Some(b)) => (Some(a + b), self.lo_inc && other.lo_inc),
            _ => (None, false),
        };
        let (hi, hi_inc) = match (&self.hi, &other.hi) {
            (Some(a), Some(b)) => (Some(a + b), self.hi_inc && other.hi_inc),
            _ => (None, false),
        };
        Self {
            lo,
            hi,
            lo_inc,
            hi_inc,
        }
    }

    pub fn neg(&self) -> Self {
        Self {
            lo: self.hi.as_ref().map(|v| -v),
            hi: self.lo.as_ref().map(|v| -v),
            lo_inc: self.hi_inc,
            hi_inc: self.lo_inc,
        }
    }

    pub fn sub(&self, other: &Self) -> Self {
        self.add(&other.neg())
    }

    pub fn scale(&self, k: &ExactRat) -> Self {
        if self.is_empty() {
            return Self::empty();
        }
        if k.is_zero() {
            return Self::point(ExactRat::zero());
        }
        if k.is_positive() {
            Self {
                lo: self.lo.as_ref().map(|v| v * k),
                hi: self.hi.as_ref().map(|v| v * k),
                lo_inc: self.lo_inc,
                hi_inc: self.hi_inc,
            }
        } else {
            Self {
                lo: self.hi.as_ref().map(|v| v * k),
                hi: self.lo.as_ref().map(|v| v * k),
                lo_inc: self.hi_inc,
                hi_inc: self.lo_inc,
            }
        }
    }

    pub fn mul(&self, other: &Self) -> Self {
        if self.is_empty() || other.is_empty() {
            return Self::empty();
        }
        if self.as_point().is_some_and(ExactRat::is_zero)
            || other.as_point().is_some_and(ExactRat::is_zero)
        {
            return Self::point(ExactRat::zero());
        }
        let (Some(a_lo), Some(a_hi), Some(b_lo), Some(b_hi)) =
            (&self.lo, &self.hi, &other.lo, &other.hi)
        else {
            return Self::unbounded();
        };
        let corners = [
            (a_lo * b_lo, self.lo_inc && other.lo_inc),
            (a_lo * b_hi, self.lo_inc && other.hi_inc),
            (a_hi * b_lo, self.hi_inc && other.lo_inc),
            (a_hi * b_hi, self.hi_inc && other.hi_inc),
        ];
        let mut lo = corners[0].0.clone();
        let mut lo_inc = corners[0].1;
        let mut hi = corners[0].0.clone();
        let mut hi_inc = corners[0].1;
        for (val, inc) in &corners[1..] {
            match val.cmp(&lo) {
                Ordering::Less => {
                    lo = val.clone();
                    lo_inc = *inc;
                }
                Ordering::Equal => {
                    lo_inc = lo_inc || *inc;
                }
                Ordering::Greater => {}
            }
            match val.cmp(&hi) {
                Ordering::Greater => {
                    hi = val.clone();
                    hi_inc = *inc;
                }
                Ordering::Equal => {
                    hi_inc = hi_inc || *inc;
                }
                Ordering::Less => {}
            }
        }
        Self {
            lo: Some(lo),
            hi: Some(hi),
            lo_inc,
            hi_inc,
        }
    }

    /// Safe interval division; returns unbounded when `other` contains zero.
    pub fn div(&self, other: &Self) -> Self {
        if self.is_empty() || other.is_empty() || other.contains_zero() {
            return Self::unbounded();
        }
        let (Some(b_lo), Some(b_hi)) = (&other.lo, &other.hi) else {
            return Self::unbounded();
        };
        let (Some(inv_lo), Some(inv_hi)) = (
            ExactRat::one().checked_div_ref(b_hi),
            ExactRat::one().checked_div_ref(b_lo),
        ) else {
            return Self::unbounded();
        };
        let inv = Self {
            lo: Some(inv_lo),
            hi: Some(inv_hi),
            lo_inc: other.hi_inc,
            hi_inc: other.lo_inc,
        };
        self.mul(&inv)
    }

    /// Expand closed/open bounds symmetrically by `tol >= 0` (preserving strict/closed flags).
    pub fn expand(&self, tol: &ExactRat) -> Self {
        if self.is_empty() {
            return Self::empty();
        }
        Self {
            lo: self.lo.as_ref().map(|v| v - tol),
            hi: self.hi.as_ref().map(|v| v + tol),
            lo_inc: self.lo_inc,
            hi_inc: self.hi_inc,
        }
    }
}
