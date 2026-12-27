//! Affine 2D transforms, normalized DLT homographies, and Jacobi SVD/eigensolvers.

mod eigen;
mod homography;

pub use eigen::{jacobi_symmetric_eigen, jacobi_symmetric_eigen_3x3, jacobian_2x2_metrics};
pub use homography::{
    Homography3x3, PerspectiveFit, fit_normalized_dlt, is_trapezoid_significant, ransac_homography,
};

use anyhow::{Result, ensure};

/// Maximum allowed spectral condition number of a normalized homography.
pub const HOMOGRAPHY_COND2_MAX: f64 = 50.0;
/// Minimum allowed projective corner homogeneous weight.
pub const HOMOGRAPHY_MIN_CORNER_W: f64 = 0.1;
/// Trapezoid activation angle difference threshold in degrees.
pub const TRAPEZOID_ANGLE_DIFF_DEG: f64 = 1.2;

/// Canonical decimal string without `-0` or trailing zeros.
pub fn format_decimal_canonical(v: f64) -> String {
    if !v.is_finite() || v.abs() < 1e-12 {
        return "0".to_string();
    }
    let s = format!("{v:.12}");
    let trimmed = s.trim_end_matches('0').trim_end_matches('.');
    if trimmed.is_empty() || trimmed == "-0" {
        "0".to_string()
    } else {
        trimmed.to_string()
    }
}

/// 2D affine matrix `[a, b, c, d, e, f]` mapping `(x, y) -> (a*x + c*y + e, b*x + d*y + f)`.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Affine2D {
    pub m: [f64; 6],
}

impl Affine2D {
    pub const fn identity() -> Self {
        Self {
            m: [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        }
    }

    pub const fn new(a: f64, b: f64, c: f64, d: f64, e: f64, f: f64) -> Self {
        Self {
            m: [a, b, c, d, e, f],
        }
    }

    pub fn translation(tx: f64, ty: f64) -> Self {
        Self::new(1.0, 0.0, 0.0, 1.0, tx, ty)
    }

    pub fn scale(sx: f64, sy: f64) -> Self {
        Self::new(sx, 0.0, 0.0, sy, 0.0, 0.0)
    }

    /// Rotation around image center mapping `before` `(w, h)` into `after` `(w, h)`.
    pub fn rotate_around_center(angle_cw_deg: f64, before: (f64, f64), after: (f64, f64)) -> Self {
        let rad = angle_cw_deg.to_radians();
        let mut c = rad.cos();
        let mut s = rad.sin();
        if c.abs() <= 1e-14 {
            c = 0.0;
        }
        if s.abs() <= 1e-14 {
            s = 0.0;
        }
        let t1 = Self::translation(-before.0 * 0.5, -before.1 * 0.5);
        let rot = Self::new(c, s, -s, c, 0.0, 0.0);
        let t2 = Self::translation(after.0 * 0.5, after.1 * 0.5);
        t2.then(&rot.then(&t1))
    }

    /// Compose `self(other(p))`.
    pub fn then(&self, other: &Self) -> Self {
        let [g, h, i, j, k, l] = self.m;
        let [a, b, c, d, e, f] = other.m;
        Self::new(
            g * a + i * b,
            h * a + j * b,
            g * c + i * d,
            h * c + j * d,
            g * e + i * f + k,
            h * e + j * f + l,
        )
    }

    #[inline]
    pub fn apply(&self, p: (f64, f64)) -> (f64, f64) {
        let [a, b, c, d, e, f] = self.m;
        (a * p.0 + c * p.1 + e, b * p.0 + d * p.1 + f)
    }

    pub fn inverse(&self) -> Result<Self> {
        let [a, b, c, d, e, f] = self.m;
        let det = a * d - b * c;
        ensure!(
            self.m.iter().all(|v| v.is_finite()) && det.abs() > 1e-14,
            "singular_affine"
        );
        Ok(Self::new(
            d / det,
            -b / det,
            -c / det,
            a / det,
            (c * f - d * e) / det,
            (b * e - a * f) / det,
        ))
    }

    pub fn is_identity(&self) -> bool {
        let id = Self::identity().m;
        self.m.iter().zip(id).all(|(a, b)| (a - b).abs() < 1e-12)
    }

    pub fn to_decimals(&self) -> Vec<String> {
        self.m
            .iter()
            .copied()
            .map(format_decimal_canonical)
            .collect()
    }
}
