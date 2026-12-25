//! `SO(2)` Step 1: full-range `(-45°, +45°]` deskew via orthogonal LSD histogram + windowed 2D FFT fallback.

use crate::remap::{GrayImage, box_area_downscale_gray, resize_bilinear_gray};
use std::f64::consts::PI;

pub const SKEW_DEAD_ZONE_DEG: f64 = 0.15;
pub const SKEW_AGREEMENT_DEG: f64 = 0.8;
pub const SKEW_PEAK_RATIO_MIN: f64 = 2.0;
pub const SKEW_MIN_INLIERS: usize = 10;
pub const ORTHO_BONUS_BETA: f64 = 2.0;
pub const HIST_BINS: usize = 1800; // 0.1 degree step over [0, 180)
pub const HIST_SIGMA_DEG: f64 = 0.4;

#[derive(Debug, Clone)]
pub struct SkewEstimate {
    pub angle_deg: f64,
    pub method: String,
    pub n_inliers: usize,
    pub peak_ratio: f64,
    pub fft_angle_deg: Option<f64>,
    pub agreement_ok: bool,
}

#[derive(Debug, Clone, Copy)]
struct Segment {
    angle_deg_180: f64,
    length: f64,
}

/// Detect dominant fine skew angle in `(-45°, +45°]` using orthogonal weighted gradient segments.
pub fn estimate_skew(gray: &GrayImage) -> SkewEstimate {
    let max_dim = gray.width.max(gray.height);
    let small = if max_dim > 1280 {
        let scale = 1280.0 / max_dim as f64;
        box_area_downscale_gray(
            gray,
            (gray.width as f64 * scale).round() as usize,
            (gray.height as f64 * scale).round() as usize,
        )
    } else {
        gray.clone()
    };
    let segments = extract_lsd_segments(&small);
    let n_inliers = segments.len();
    if n_inliers >= SKEW_MIN_INLIERS {
        let (lsd_angle, peak_ratio) = orthogonal_histogram_peak(&segments);
        if peak_ratio >= SKEW_PEAK_RATIO_MIN {
            let final_angle = apply_dead_zone(fold_to_pm45(lsd_angle));
            return SkewEstimate {
                angle_deg: final_angle,
                method: "lsd_ortho_h180".to_string(),
                n_inliers,
                peak_ratio,
                fft_angle_deg: None,
                agreement_ok: true,
            };
        }
    }
    let (fft_angle, fft_ratio) = estimate_skew_fft(&small);
    let folded_fft = fold_to_pm45(fft_angle);
    if n_inliers >= 4 {
        let (lsd_angle, _) = orthogonal_histogram_peak(&segments);
        let folded_lsd = fold_to_pm45(lsd_angle);
        let diff = (folded_lsd - folded_fft).abs();
        let agree = diff <= SKEW_AGREEMENT_DEG;
        let angle = if agree {
            apply_dead_zone(0.5 * (folded_lsd + folded_fft))
        } else {
            apply_dead_zone(folded_fft)
        };
        return SkewEstimate {
            angle_deg: angle,
            method: "fft_tukey_fallback".to_string(),
            n_inliers,
            peak_ratio: fft_ratio,
            fft_angle_deg: Some(folded_fft),
            agreement_ok: agree,
        };
    }
    SkewEstimate {
        angle_deg: apply_dead_zone(folded_fft),
        method: "fft_tukey_fallback".to_string(),
        n_inliers,
        peak_ratio: fft_ratio,
        fft_angle_deg: Some(folded_fft),
        agreement_ok: true,
    }
}

/// Fold an orientation angle in `[0, 180)` into `(-45°, +45°]`.
pub fn fold_to_pm45(deg: f64) -> f64 {
    let mut a = deg.rem_euclid(90.0);
    if a > 45.0 {
        a -= 90.0;
    }
    a
}

#[inline]
fn apply_dead_zone(deg: f64) -> f64 {
    if deg.abs() < SKEW_DEAD_ZONE_DEG {
        0.0
    } else {
        deg
    }
}

/// Lightweight LSD-style gradient region-growing detector using orthogonal tangent voting.
fn extract_lsd_segments(img: &GrayImage) -> Vec<Segment> {
    let w = img.width;
    let h = img.height;
    if w < 16 || h < 16 {
        return Vec::new();
    }
    let min_len = 12.0f64.max(0.015 * (w.min(h) as f64));
    let mut mag = vec![0.0f32; w * h];
    let mut ang = vec![0.0f32; w * h];
    let grad_thresh = 24.0f32;
    for y in 1..(h - 1) {
        for x in 1..(w - 1) {
            let tl = img.data[(y - 1) * w + (x - 1)] as f32;
            let tc = img.data[(y - 1) * w + x] as f32;
            let tr = img.data[(y - 1) * w + (x + 1)] as f32;
            let ml = img.data[y * w + (x - 1)] as f32;
            let mr = img.data[y * w + (x + 1)] as f32;
            let bl = img.data[(y + 1) * w + (x - 1)] as f32;
            let bc = img.data[(y + 1) * w + x] as f32;
            let br = img.data[(y + 1) * w + (x + 1)] as f32;
            let gx = (tr + 2.0 * mr + br) - (tl + 2.0 * ml + bl);
            let gy = (bl + 2.0 * bc + br) - (tl + 2.0 * tc + tr);
            let g = (gx * gx + gy * gy).sqrt() * 0.25;
            let idx = y * w + x;
            mag[idx] = g;
            if g >= grad_thresh {
                // Edge tangent is perpendicular to gradient vector (gy, -gx).
                let t = (-gx as f64).atan2(gy as f64).to_degrees().rem_euclid(180.0);
                ang[idx] = t as f32;
            }
        }
    }
    // Region growing along consistent edge tangent angles (`±10°`).
    let mut used = vec![false; w * h];
    let mut segments = Vec::new();
    let mut stack = Vec::new();
    let cos_tol = 28.0f64.to_radians();
    for y in 1..(h - 1) {
        for x in 1..(w - 1) {
            let seed = y * w + x;
            if used[seed] || mag[seed] < grad_thresh {
                continue;
            }
            used[seed] = true;
            // Keep region growing locked to the running average tangent angle.
            let mut sum_sin2 = 0.0f64;
            let mut sum_cos2 = 0.0f64;
            let mut sum_w = 0.0f64;
            let mut sum_x = 0.0f64;
            let mut sum_y = 0.0f64;
            let mut sum_xx = 0.0f64;
            let mut sum_yy = 0.0f64;
            let mut sum_xy = 0.0f64;
            let mut count = 0usize;
            let mut ref_rad;
            stack.push((x, y));
            while let Some((cx, cy)) = stack.pop() {
                let ci = cy * w + cx;
                let wi = mag[ci] as f64;
                let r = (ang[ci] as f64).to_radians();
                sum_sin2 += wi * (2.0 * r).sin();
                sum_cos2 += wi * (2.0 * r).cos();
                sum_w += wi;
                ref_rad = 0.5 * sum_sin2.atan2(sum_cos2);
                let fx = cx as f64;
                let fy = cy as f64;
                sum_x += wi * fx;
                sum_y += wi * fy;
                sum_xx += wi * fx * fx;
                sum_yy += wi * fy * fy;
                sum_xy += wi * fx * fy;
                count += 1;
                if count >= 4096 {
                    break;
                }
                for dy in -1isize..=1 {
                    for dx in -1isize..=1 {
                        if dx == 0 && dy == 0 {
                            continue;
                        }
                        let nx = (cx as isize + dx) as usize;
                        let ny = (cy as isize + dy) as usize;
                        if nx == 0 || ny == 0 || nx >= w - 1 || ny >= h - 1 {
                            continue;
                        }
                        let ni = ny * w + nx;
                        if used[ni] || mag[ni] < grad_thresh {
                            continue;
                        }
                        let nr = (ang[ni] as f64).to_radians();
                        let d = (nr - ref_rad).sin().abs().asin();
                        if d <= cos_tol {
                            used[ni] = true;
                            stack.push((nx, ny));
                        }
                    }
                }
            }
            if count < 6 || sum_w <= 0.0 {
                continue;
            }
            let mx = sum_x / sum_w;
            let my = sum_y / sum_w;
            let cxx = (sum_xx / sum_w - mx * mx).max(0.0);
            let cyy = (sum_yy / sum_w - my * my).max(0.0);
            let cxy = sum_xy / sum_w - mx * my;
            let disc = ((cxx - cyy) * (cxx - cyy) + 4.0 * cxy * cxy).sqrt();
            let l1 = (0.5 * (cxx + cyy + disc)).max(0.0);
            let l2 = (0.5 * (cxx + cyy - disc)).max(0.0);
            // Major axis length approximation for a uniform segment: sqrt(12 * lambda_1).
            let length = (12.0 * l1).sqrt();
            if length >= min_len && l1 > 4.0 * l2.max(0.05) {
                let theta = 0.5 * (2.0 * cxy).atan2(cxx - cyy);
                let mut deg = theta.to_degrees().rem_euclid(180.0);
                // Blend minor fallback check using doubled gradient angle.
                if !deg.is_finite() {
                    deg = (0.5 * sum_sin2.atan2(sum_cos2))
                        .to_degrees()
                        .rem_euclid(180.0);
                }
                segments.push(Segment {
                    angle_deg_180: deg,
                    length,
                });
            }
        }
    }
    segments
}

/// Build Gaussian-smoothed `H_180` (`0.1°` bins, `w_k = L_k^1.5`, `sigma = 0.4°`, `beta = 2.0`).
fn orthogonal_histogram_peak(segments: &[Segment]) -> (f64, f64) {
    let mut hist = vec![0.0f64; HIST_BINS];
    let step_deg = 180.0 / HIST_BINS as f64;
    let sigma_bins = HIST_SIGMA_DEG / step_deg;
    let radius = (sigma_bins * 3.0).ceil() as isize;
    let inv_2s2 = 1.0 / (2.0 * sigma_bins * sigma_bins);
    for seg in segments {
        let w = seg.length.powf(1.5);
        let center_f = seg.angle_deg_180 / step_deg;
        let center = center_f.round() as isize;
        for d in -radius..=radius {
            let b = (center + d).rem_euclid(HIST_BINS as isize) as usize;
            let dist = (center + d) as f64 - center_f;
            hist[b] += w * (-dist * dist * inv_2s2).exp();
        }
    }
    // Fold orthogonal peak bonus `beta = 2.0` across `90°` (`900` bins).
    let half = HIST_BINS / 2;
    let mut scores = vec![0.0f64; half];
    for (i, slot) in scores.iter_mut().enumerate() {
        let a = hist[i];
        let b = hist[i + half];
        *slot = a + b + ORTHO_BONUS_BETA * a.min(b);
    }
    let (best_i, &best_v) = scores
        .iter()
        .enumerate()
        .max_by(|a, b| a.1.total_cmp(b.1))
        .unwrap_or((0, &0.0));
    let mut sorted = scores.clone();
    sorted.sort_by(f64::total_cmp);
    let med = sorted[sorted.len() / 2].max(1e-9);
    let peak_ratio = best_v / med;
    let prev = scores[(best_i + half - 1) % half];
    let next = scores[(best_i + 1) % half];
    let denom = prev - 2.0 * best_v + next;
    let delta = if denom.abs() > 1e-12 {
        (0.5 * (prev - next) / denom).clamp(-0.5, 0.5)
    } else {
        0.0
    };
    ((best_i as f64 + delta) * step_deg, peak_ratio)
}

fn tukey_window(n: usize, alpha: f64) -> Vec<f64> {
    let mut w = vec![1.0f64; n];
    if n <= 1 || alpha <= 0.0 {
        return w;
    }
    let edge = alpha * (n - 1) as f64 * 0.5;
    for (i, slot) in w.iter_mut().enumerate() {
        let x = i as f64;
        if x < edge {
            *slot = 0.5 * (1.0 + (PI * (x / edge - 1.0)).cos());
        } else if x > (n - 1) as f64 - edge {
            *slot = 0.5 * (1.0 + (PI * ((x - (n - 1) as f64) / edge + 1.0)).cos());
        }
    }
    w
}

/// Pure-Rust iterative radix-2 Cooley-Tukey 1D FFT.
fn fft_1d(re: &mut [f64], im: &mut [f64]) {
    let n = re.len();
    let mut j = 0usize;
    for i in 1..n {
        let mut bit = n >> 1;
        while j & bit != 0 {
            j ^= bit;
            bit >>= 1;
        }
        j ^= bit;
        if i < j {
            re.swap(i, j);
            im.swap(i, j);
        }
    }
    let mut len = 2usize;
    while len <= n {
        let ang = -2.0 * PI / len as f64;
        let (wlen_r, wlen_i) = (ang.cos(), ang.sin());
        let half = len / 2;
        for start in (0..n).step_by(len) {
            let mut wr = 1.0;
            let mut wi = 0.0;
            for k in 0..half {
                let ur = re[start + k];
                let ui = im[start + k];
                let vr = re[start + k + half] * wr - im[start + k + half] * wi;
                let vi = re[start + k + half] * wi + im[start + k + half] * wr;
                re[start + k] = ur + vr;
                im[start + k] = ui + vi;
                re[start + k + half] = ur - vr;
                im[start + k + half] = ui - vi;
                let next_wr = wr * wlen_r - wi * wlen_i;
                wi = wr * wlen_i + wi * wlen_r;
                wr = next_wr;
            }
        }
        len <<= 1;
    }
}

/// Windowed 2D FFT deskew fallback (Tukey `alpha = 0.25`, folded at `90°`).
pub fn estimate_skew_fft(gray: &GrayImage) -> (f64, f64) {
    let n = 256usize;
    let sq = resize_bilinear_gray(gray, n, n);
    let win = tukey_window(n, 0.25);
    let mut re = vec![0.0f64; n * n];
    let mut im = vec![0.0f64; n * n];
    let mean = sq.data.iter().map(|&v| v as f64).sum::<f64>() / (n * n) as f64;
    for y in 0..n {
        let wy = win[y];
        for x in 0..n {
            let v = (sq.get(x, y) as f64 - mean) * wy * win[x];
            re[y * n + x] = v;
        }
    }
    for y in 0..n {
        let s = y * n;
        fft_1d(&mut re[s..s + n], &mut im[s..s + n]);
    }
    let mut col_r = vec![0.0f64; n];
    let mut col_i = vec![0.0f64; n];
    for x in 0..n {
        for y in 0..n {
            col_r[y] = re[y * n + x];
            col_i[y] = im[y * n + x];
        }
        fft_1d(&mut col_r, &mut col_i);
        for y in 0..n {
            re[y * n + x] = col_r[y];
            im[y * n + x] = col_i[y];
        }
    }
    // Accumulate radial-angular energy folded into [0, 90) with 0.1° resolution (900 bins).
    let bins = 900usize;
    let mut radial = vec![0.0f64; bins];
    let half = (n / 2) as isize;
    for fy in -half..half {
        let y = (fy.rem_euclid(n as isize)) as usize;
        for fx in -half..half {
            let r2 = (fx * fx + fy * fy) as f64;
            if r2 < 36.0 || r2 > (half as f64 * 0.85).powi(2) {
                continue;
            }
            let x = (fx.rem_euclid(n as isize)) as usize;
            let idx = y * n + x;
            let p = (1.0 + re[idx] * re[idx] + im[idx] * im[idx]).ln();
            // Frequency peak perpendicular to text lines -> rotate by 90° for line angle.
            let deg = ((fy as f64).atan2(fx as f64).to_degrees() + 90.0).rem_euclid(90.0);
            let b = ((deg * 10.0).round() as usize) % bins;
            radial[b] += p;
        }
    }
    // Light smoothing across ±0.4°.
    let mut smooth = vec![0.0f64; bins];
    for (i, slot) in smooth.iter_mut().enumerate() {
        let mut s = 0.0f64;
        for d in -4isize..=4 {
            let j = (i as isize + d).rem_euclid(bins as isize) as usize;
            s += radial[j];
        }
        *slot = s / 9.0;
    }
    let (best_i, &best_v) = smooth
        .iter()
        .enumerate()
        .max_by(|a, b| a.1.total_cmp(b.1))
        .unwrap_or((0, &0.0));
    let mut sorted = smooth.clone();
    sorted.sort_by(f64::total_cmp);
    let med = sorted[sorted.len() / 2].max(1e-9);
    (best_i as f64 * 0.1, best_v / med)
}
