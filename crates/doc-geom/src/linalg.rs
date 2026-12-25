//! Affine 2D transforms, normalized DLT homographies, and Jacobi SVD/eigensolvers.

use anyhow::{Result, bail, ensure};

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

/// Jacobi eigensolver for a 3x3 symmetric matrix. Returns `(eigenvalues, eigenvectors_cols)`.
pub fn jacobi_symmetric_eigen_3x3(mut a: [[f64; 3]; 3]) -> ([f64; 3], [[f64; 3]; 3]) {
    let mut v = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]];
    for _ in 0..64 {
        let (mut p, mut q, mut max_off) = (0, 1, a[0][1].abs());
        if a[0][2].abs() > max_off {
            p = 0;
            q = 2;
            max_off = a[0][2].abs();
        }
        if a[1][2].abs() > max_off {
            p = 1;
            q = 2;
            max_off = a[1][2].abs();
        }
        if max_off < 1e-15 {
            break;
        }
        let app = a[p][p];
        let aqq = a[q][q];
        let apq = a[p][q];
        let tau = (aqq - app) / (2.0 * apq);
        let t = if tau >= 0.0 {
            1.0 / (tau + (1.0 + tau * tau).sqrt())
        } else {
            -1.0 / (-tau + (1.0 + tau * tau).sqrt())
        };
        let c = 1.0 / (1.0 + t * t).sqrt();
        let s = t * c;
        let mut col_p = [0.0f64; 3];
        let mut col_q = [0.0f64; 3];
        for (k, row) in a.iter_mut().enumerate() {
            if k != p && k != q {
                let akp = row[p];
                let akq = row[q];
                row[p] = c * akp - s * akq;
                row[q] = s * akp + c * akq;
                col_p[k] = row[p];
                col_q[k] = row[q];
            }
        }
        for (k, (&vp, &vq)) in col_p.iter().zip(&col_q).enumerate() {
            if k != p && k != q {
                a[p][k] = vp;
                a[q][k] = vq;
            }
        }
        a[p][p] = c * c * app - 2.0 * s * c * apq + s * s * aqq;
        a[q][q] = s * s * app + 2.0 * s * c * apq + c * c * aqq;
        a[p][q] = 0.0;
        a[q][p] = 0.0;
        for row in &mut v {
            let vkp = row[p];
            let vkq = row[q];
            row[p] = c * vkp - s * vkq;
            row[q] = s * vkp + c * vkq;
        }
    }
    ([a[0][0], a[1][1], a[2][2]], v)
}

/// Jacobi eigensolver for a 9x9 symmetric matrix returning the smallest eigenvector.
fn smallest_eigenvector_9x9(mut a: [[f64; 9]; 9]) -> [f64; 9] {
    let mut v = [[0.0f64; 9]; 9];
    for (i, row) in v.iter_mut().enumerate() {
        row[i] = 1.0;
    }
    for _ in 0..240 {
        let (mut p, mut q, mut max_off) = (0, 1, 0.0f64);
        for (i, row) in a.iter().enumerate() {
            for (j, &val) in row.iter().enumerate().skip(i + 1) {
                if val.abs() > max_off {
                    max_off = val.abs();
                    p = i;
                    q = j;
                }
            }
        }
        if max_off < 1e-14 {
            break;
        }
        let app = a[p][p];
        let aqq = a[q][q];
        let apq = a[p][q];
        let tau = (aqq - app) / (2.0 * apq);
        let t = if tau >= 0.0 {
            1.0 / (tau + (1.0 + tau * tau).sqrt())
        } else {
            -1.0 / (-tau + (1.0 + tau * tau).sqrt())
        };
        let c = 1.0 / (1.0 + t * t).sqrt();
        let s = t * c;
        let mut col_p = [0.0f64; 9];
        let mut col_q = [0.0f64; 9];
        for (k, row) in a.iter_mut().enumerate() {
            if k != p && k != q {
                let akp = row[p];
                let akq = row[q];
                row[p] = c * akp - s * akq;
                row[q] = s * akp + c * akq;
                col_p[k] = row[p];
                col_q[k] = row[q];
            }
        }
        for (k, (&vp, &vq)) in col_p.iter().zip(&col_q).enumerate() {
            if k != p && k != q {
                a[p][k] = vp;
                a[q][k] = vq;
            }
        }
        a[p][p] = c * c * app - 2.0 * s * c * apq + s * s * aqq;
        a[q][q] = s * s * app + 2.0 * s * c * apq + c * c * aqq;
        a[p][q] = 0.0;
        a[q][p] = 0.0;
        for row in &mut v {
            let vkp = row[p];
            let vkq = row[q];
            row[p] = c * vkp - s * vkq;
            row[q] = s * vkp + c * vkq;
        }
    }
    let min_idx = (0..9)
        .min_by(|&i, &j| a[i][i].total_cmp(&a[j][j]))
        .unwrap_or(8);
    let mut out = [0.0; 9];
    for (slot, row) in out.iter_mut().zip(&v) {
        *slot = row[min_idx];
    }
    out
}

/// Singular values `(sigma_max, sigma_min)` of a 2x2 Jacobian matrix.
pub fn jacobian_2x2_metrics(j: [[f64; 2]; 2]) -> (f64, f64, f64) {
    let det = j[0][0] * j[1][1] - j[0][1] * j[1][0];
    let a = j[0][0] * j[0][0] + j[1][0] * j[1][0];
    let b = j[0][0] * j[0][1] + j[1][0] * j[1][1];
    let d = j[0][1] * j[0][1] + j[1][1] * j[1][1];
    let tr = a + d;
    let disc = ((a - d) * (a - d) + 4.0 * b * b).sqrt();
    let s1 = (0.5 * (tr + disc)).max(0.0).sqrt();
    let s2 = (0.5 * (tr - disc)).max(0.0).sqrt();
    let aniso = if s2 > 1e-12 { s1 / s2 } else { f64::INFINITY };
    (det, s1, aniso)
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
