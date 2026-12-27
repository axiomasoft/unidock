//! 3x3 projective homographies, normalized DLT fitting, and deterministic RANSAC.

use super::eigen::{jacobi_symmetric_eigen_3x3, smallest_eigenvector_9x9};
use super::{
    HOMOGRAPHY_COND2_MAX, HOMOGRAPHY_MIN_CORNER_W, TRAPEZOID_ANGLE_DIFF_DEG,
    format_decimal_canonical,
};
use anyhow::{Result, bail, ensure};

/// 3x3 projective homography in row-major order.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Homography3x3 {
    pub h: [[f64; 3]; 3],
}

impl Homography3x3 {
    pub const fn identity() -> Self {
        Self {
            h: [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
        }
    }

    pub fn from_row_major(v: [f64; 9]) -> Self {
        Self {
            h: [[v[0], v[1], v[2]], [v[3], v[4], v[5]], [v[6], v[7], v[8]]],
        }
    }

    pub fn to_row_major(&self) -> [f64; 9] {
        [
            self.h[0][0],
            self.h[0][1],
            self.h[0][2],
            self.h[1][0],
            self.h[1][1],
            self.h[1][2],
            self.h[2][0],
            self.h[2][1],
            self.h[2][2],
        ]
    }

    pub fn mul(&self, rhs: &Self) -> Self {
        let mut out = [[0.0; 3]; 3];
        for (r, out_row) in out.iter_mut().enumerate() {
            for (c, slot) in out_row.iter_mut().enumerate() {
                *slot = (0..3).map(|k| self.h[r][k] * rhs.h[k][c]).sum();
            }
        }
        Self { h: out }
    }

    #[inline]
    pub fn apply_w(&self, p: (f64, f64)) -> (f64, f64, f64) {
        let x = self.h[0][0] * p.0 + self.h[0][1] * p.1 + self.h[0][2];
        let y = self.h[1][0] * p.0 + self.h[1][1] * p.1 + self.h[1][2];
        let w = self.h[2][0] * p.0 + self.h[2][1] * p.1 + self.h[2][2];
        (x, y, w)
    }

    #[inline]
    pub fn apply(&self, p: (f64, f64)) -> Result<(f64, f64)> {
        let (x, y, w) = self.apply_w(p);
        ensure!(w.is_finite() && w.abs() > 1e-12, "projective_horizon");
        Ok((x / w, y / w))
    }

    pub fn inverse(&self) -> Result<Self> {
        let m = &self.h;
        let c00 = m[1][1] * m[2][2] - m[1][2] * m[2][1];
        let c01 = -(m[1][0] * m[2][2] - m[1][2] * m[2][0]);
        let c02 = m[1][0] * m[2][1] - m[1][1] * m[2][0];
        let det = m[0][0] * c00 + m[0][1] * c01 + m[0][2] * c02;
        ensure!(det.is_finite() && det.abs() > 1e-14, "singular_homography");
        let inv_det = 1.0 / det;
        let out = [
            [
                c00 * inv_det,
                -(m[0][1] * m[2][2] - m[0][2] * m[2][1]) * inv_det,
                (m[0][1] * m[1][2] - m[0][2] * m[1][1]) * inv_det,
            ],
            [
                c01 * inv_det,
                (m[0][0] * m[2][2] - m[0][2] * m[2][0]) * inv_det,
                -(m[0][0] * m[1][2] - m[0][2] * m[1][0]) * inv_det,
            ],
            [
                c02 * inv_det,
                -(m[0][0] * m[2][1] - m[0][1] * m[2][0]) * inv_det,
                (m[0][0] * m[1][1] - m[0][1] * m[1][0]) * inv_det,
            ],
        ];
        Ok(Self { h: out })
    }

    /// Spectral condition number `sigma_max / sigma_min` via 3x3 Jacobi eigendecomposition.
    pub fn condition_number(&self) -> f64 {
        let mut ata = [[0.0f64; 3]; 3];
        for (r, ata_row) in ata.iter_mut().enumerate() {
            for (c, slot) in ata_row.iter_mut().enumerate() {
                *slot = (0..3).map(|k| self.h[k][r] * self.h[k][c]).sum();
            }
        }
        let (evals, _) = jacobi_symmetric_eigen_3x3(ata);
        let max_ev = evals[0].max(evals[1]).max(evals[2]).max(0.0);
        let min_ev = evals[0].min(evals[1]).min(evals[2]);
        if min_ev <= 1e-18 {
            return f64::INFINITY;
        }
        (max_ev / min_ev).sqrt()
    }

    pub fn min_corner_w(&self, width: f64, height: f64) -> f64 {
        [(0.0, 0.0), (width, 0.0), (width, height), (0.0, height)]
            .into_iter()
            .map(|p| self.apply_w(p).2)
            .fold(f64::INFINITY, f64::min)
    }

    pub fn to_decimals(&self) -> Vec<String> {
        self.to_row_major()
            .into_iter()
            .map(format_decimal_canonical)
            .collect()
    }
}

/// Result of a gated normalized DLT perspective fit in `[0, 1]^2`.
#[derive(Debug, Clone)]
pub struct PerspectiveFit {
    pub homography: Homography3x3,
    pub cond_2: f64,
    pub min_corner_w: f64,
    pub applied: bool,
}

fn edge_angle_deg(a: (f64, f64), b: (f64, f64)) -> f64 {
    (b.1 - a.1).atan2(b.0 - a.0).to_degrees()
}

fn abs_angle_diff(a: f64, b: f64) -> f64 {
    let d = (a - b).rem_euclid(360.0);
    d.min(360.0 - d)
}

/// Check trapezoid angle threshold against `TRAPEZOID_ANGLE_DIFF_DEG` (1.2°).
pub fn is_trapezoid_significant(quad: &[(f64, f64); 4]) -> bool {
    let [tl, tr, br, bl] = *quad;
    let alpha_t = edge_angle_deg(tl, tr);
    let alpha_b = edge_angle_deg(bl, br);
    let alpha_l = edge_angle_deg(tl, bl);
    let alpha_r = edge_angle_deg(tr, br);
    abs_angle_diff(alpha_l, alpha_r) > TRAPEZOID_ANGLE_DIFF_DEG
        || abs_angle_diff(alpha_t, alpha_b) > TRAPEZOID_ANGLE_DIFF_DEG
}

/// Fit normalized DLT homography in `[0, 1]^2` with conditioning and corner-weight gates.
pub fn fit_normalized_dlt(
    src: &[(f64, f64)],
    dst: &[(f64, f64)],
    width: f64,
    height: f64,
) -> Result<PerspectiveFit> {
    ensure!(src.len() >= 4 && src.len() == dst.len(), "need_4_points");
    ensure!(width > 0.0 && height > 0.0, "invalid_dims");
    let sx = 1.0 / width;
    let sy = 1.0 / height;
    let t_norm = Homography3x3::from_row_major([sx, 0.0, 0.0, 0.0, sy, 0.0, 0.0, 0.0, 1.0]);
    let t_inv = Homography3x3::from_row_major([width, 0.0, 0.0, 0.0, height, 0.0, 0.0, 0.0, 1.0]);
    let mut ata = [[0.0f64; 9]; 9];
    for (&(x, y), &(u, v)) in src.iter().zip(dst.iter()) {
        let xn = x * sx;
        let yn = y * sy;
        let un = u * sx;
        let vn = v * sy;
        let r1 = [-xn, -yn, -1.0, 0.0, 0.0, 0.0, un * xn, un * yn, un];
        let r2 = [0.0, 0.0, 0.0, -xn, -yn, -1.0, vn * xn, vn * yn, vn];
        for r in [r1, r2] {
            for i in 0..9 {
                for j in 0..9 {
                    ata[i][j] += r[i] * r[j];
                }
            }
        }
    }
    let vec = smallest_eigenvector_9x9(ata);
    let mut h_norm = Homography3x3::from_row_major(vec);
    let center_w = h_norm.apply_w((0.5, 0.5)).2;
    if center_w < 0.0 {
        h_norm = Homography3x3::from_row_major(vec.map(|x| -x));
    }
    let scale = h_norm.h[2][2];
    if scale.abs() > 1e-12 {
        h_norm = Homography3x3::from_row_major(h_norm.to_row_major().map(|x| x / scale));
    }
    let cond_2 = h_norm.condition_number();
    let min_corner_w = h_norm.min_corner_w(1.0, 1.0);
    if !cond_2.is_finite()
        || cond_2 > HOMOGRAPHY_COND2_MAX
        || min_corner_w < HOMOGRAPHY_MIN_CORNER_W
    {
        bail!("homography_gate_rejected: cond_2={cond_2:.3}, min_w={min_corner_w:.3}");
    }
    let h_px = t_inv.mul(&h_norm.mul(&t_norm));
    Ok(PerspectiveFit {
        homography: h_px,
        cond_2,
        min_corner_w,
        applied: true,
    })
}

/// Deterministic RANSAC homography estimator using normalized DLT.
pub fn ransac_homography(
    src: &[(f64, f64)],
    dst: &[(f64, f64)],
    width: f64,
    height: f64,
    inlier_thresh_px: f64,
) -> Result<(PerspectiveFit, Vec<usize>)> {
    ensure!(src.len() >= 4 && src.len() == dst.len(), "need_4_points");
    let n = src.len();
    let mut best_inliers: Vec<usize> = Vec::new();
    let mut seed: u64 = 0x9e37_79b9_7f4a_7c15;
    let max_iters = if n == 4 { 1 } else { 64 };
    for _ in 0..max_iters {
        let idx = if n == 4 {
            [0, 1, 2, 3]
        } else {
            let mut chosen = [0usize; 4];
            let mut k = 0;
            while k < 4 {
                seed ^= seed << 13;
                seed ^= seed >> 7;
                seed ^= seed << 17;
                let cand = (seed as usize) % n;
                if !chosen[..k].contains(&cand) {
                    chosen[k] = cand;
                    k += 1;
                }
            }
            chosen
        };
        let s4: Vec<_> = idx.iter().map(|&i| src[i]).collect();
        let d4: Vec<_> = idx.iter().map(|&i| dst[i]).collect();
        let Ok(fit) = fit_normalized_dlt(&s4, &d4, width, height) else {
            continue;
        };
        let mut inliers = Vec::new();
        for i in 0..n {
            if let Ok(p) = fit.homography.apply(src[i]) {
                let err = (p.0 - dst[i].0).hypot(p.1 - dst[i].1);
                if err <= inlier_thresh_px {
                    inliers.push(i);
                }
            }
        }
        if inliers.len() > best_inliers.len() {
            best_inliers = inliers;
        }
    }
    ensure!(best_inliers.len() >= 4, "ransac_insufficient_inliers");
    let s_in: Vec<_> = best_inliers.iter().map(|&i| src[i]).collect();
    let d_in: Vec<_> = best_inliers.iter().map(|&i| dst[i]).collect();
    let final_fit = fit_normalized_dlt(&s_in, &d_in, width, height)?;
    Ok((final_fit, best_inliers))
}
