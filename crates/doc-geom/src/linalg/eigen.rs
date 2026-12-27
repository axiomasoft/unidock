//! Generic symmetric Jacobi eigensolver and 2x2 Jacobian metrics.

/// Jacobi eigensolver for an `N x N` symmetric matrix.
/// Returns `(eigenvalues, eigenvectors_cols)` where column `j` corresponds to `eigenvalues[j]`.
pub fn jacobi_symmetric_eigen<const N: usize>(
    mut a: [[f64; N]; N],
    max_iters: usize,
    tol: f64,
) -> ([f64; N], [[f64; N]; N]) {
    let mut v = [[0.0f64; N]; N];
    for (i, row) in v.iter_mut().enumerate() {
        row[i] = 1.0;
    }
    if N >= 2 {
        for _ in 0..max_iters {
            let (mut p, mut q, mut max_off) = (0, 1, 0.0f64);
            for (i, row) in a.iter().enumerate() {
                for (j, &val) in row.iter().enumerate().skip(i + 1) {
                    let av = val.abs();
                    if av > max_off {
                        max_off = av;
                        p = i;
                        q = j;
                    }
                }
            }
            if max_off < tol {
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
            let mut col_p = [0.0f64; N];
            let mut col_q = [0.0f64; N];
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
    }
    let mut evals = [0.0f64; N];
    for (i, slot) in evals.iter_mut().enumerate() {
        *slot = a[i][i];
    }
    (evals, v)
}

/// Jacobi eigensolver for a 3x3 symmetric matrix. Returns `(eigenvalues, eigenvectors_cols)`.
pub fn jacobi_symmetric_eigen_3x3(a: [[f64; 3]; 3]) -> ([f64; 3], [[f64; 3]; 3]) {
    jacobi_symmetric_eigen::<3>(a, 64, 1e-15)
}

/// Returns the eigenvector corresponding to the smallest eigenvalue of a 9x9 symmetric matrix.
pub(super) fn smallest_eigenvector_9x9(a: [[f64; 9]; 9]) -> [f64; 9] {
    let (evals, v) = jacobi_symmetric_eigen::<9>(a, 240, 1e-14);
    let min_idx = (0..9)
        .min_by(|&i, &j| evals[i].total_cmp(&evals[j]))
        .unwrap_or(8);
    let mut out = [0.0; 9];
    for (slot, row) in out.iter_mut().zip(&v) {
        *slot = row[min_idx];
    }
    out
}

/// Singular values `(det, sigma_max, anisotropy)` of a 2x2 Jacobian matrix.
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
