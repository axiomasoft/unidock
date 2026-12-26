//! Two-branch RGB color pipeline: Branch A (evidence + CIELAB seal mask), Branch B (MaxRGB + NMF + BG + NICK).

use crate::remap::{GrayImage, RgbImage, box_area_downscale_gray};
use sha2::{Digest, Sha256};

pub const CHROMATIC_THRESHOLD: f64 = 18.0;
pub const SEAL_AREA_TRIGGER_RATIO: f64 = 0.002;
pub const NMF_DARK_BLUE_RATIO: f64 = 0.65;
pub const NICK_K_DEFAULT: f64 = -0.15;

#[derive(Debug, Clone)]
pub struct SealCandidate {
    pub bbox: [usize; 4],
    pub chromatic_pixels: usize,
    pub chromatic_ratio: f64,
    pub confidence: f64,
}

#[derive(Debug, Clone)]
pub struct BranchAOutput {
    pub evidence_rgb_sha256: String,
    pub chromatic_mask: Vec<bool>,
    pub chromatic_mask_ratio: f64,
    pub seal_detector_triggered: bool,
    pub seal_candidates: Vec<SealCandidate>,
}

#[derive(Debug, Clone)]
pub struct BranchBOutput {
    pub ocr_gray: GrayImage,
    pub stamp_suppressed: bool,
    pub nmf_applied: bool,
    pub bg_normalized: bool,
}

fn srgb_lut() -> [f64; 256] {
    let mut lut = [0.0f64; 256];
    for (i, slot) in lut.iter_mut().enumerate() {
        let c = i as f64 / 255.0;
        *slot = if c <= 0.04045 {
            c / 12.92
        } else {
            ((c + 0.055) / 1.055).powf(2.4)
        };
    }
    lut
}

#[inline]
fn lab_f(t: f64) -> f64 {
    if t > 0.008_856_451_6 {
        t.cbrt()
    } else {
        7.787_037 * t + 16.0 / 116.0
    }
}

/// Convert sRGB `[r, g, b]` to CIELAB `(L*, a*, b*)` using D65 reference white.
#[inline]
pub fn rgb_to_cielab(rgb: [u8; 3], lut: &[f64; 256]) -> (f64, f64, f64) {
    let r = lut[rgb[0] as usize];
    let g = lut[rgb[1] as usize];
    let b = lut[rgb[2] as usize];
    let x = (0.412_456_4 * r + 0.357_576_1 * g + 0.180_437_5 * b) / 0.950_47;
    let y = 0.212_672_9 * r + 0.715_152_2 * g + 0.072_175_0 * b;
    let z = (0.019_333_9 * r + 0.119_192_0 * g + 0.950_304_1 * b) / 1.088_83;
    let fx = lab_f(x);
    let fy = lab_f(y);
    let fz = lab_f(z);
    (116.0 * fy - 16.0, 500.0 * (fx - fy), 200.0 * (fy - fz))
}

#[inline]
pub fn chroma_from_ab(a: f64, b: f64) -> f64 {
    a.hypot(b)
}

/// Branch A: preserve immutable RGB evidence hash and extract CIELAB chromatic seal mask.
pub fn run_branch_a(rgb: &RgbImage, layout_has_seal: bool) -> BranchAOutput {
    let mut hasher = Sha256::new();
    hasher.update(&rgb.data);
    let evidence_rgb_sha256 = hex::encode(hasher.finalize());

    let lut = srgb_lut();
    let n = rgb.width * rgb.height;
    let mut mask = vec![false; n];
    let mut chromatic_count = 0usize;
    for (i, px) in rgb.data.as_chunks::<3>().0.iter().enumerate() {
        let max_c = px[0].max(px[1]).max(px[2]);
        let min_c = px[0].min(px[1]).min(px[2]);
        // Fast exact prefilter: near-achromatic pixels cannot exceed C* > 18.
        if max_c - min_c < 14 {
            continue;
        }
        let (_, a, b) = rgb_to_cielab([px[0], px[1], px[2]], &lut);
        if chroma_from_ab(a, b) > CHROMATIC_THRESHOLD {
            mask[i] = true;
            chromatic_count += 1;
        }
    }
    let ratio = if n > 0 {
        chromatic_count as f64 / n as f64
    } else {
        0.0
    };
    let triggered = ratio > SEAL_AREA_TRIGGER_RATIO || layout_has_seal;
    let seal_candidates = if triggered {
        extract_seal_candidates(&mask, rgb.width, rgb.height)
    } else {
        Vec::new()
    };
    BranchAOutput {
        evidence_rgb_sha256,
        chromatic_mask: mask,
        chromatic_mask_ratio: ratio,
        seal_detector_triggered: triggered,
        seal_candidates,
    }
}

fn extract_seal_candidates(mask: &[bool], w: usize, h: usize) -> Vec<SealCandidate> {
    let step = (w.max(h) / 160).max(1);
    let gw = w.div_ceil(step);
    let gh = h.div_ceil(step);
    let mut grid = vec![0usize; gw * gh];
    for y in 0..h {
        let gy = y / step;
        for x in 0..w {
            if mask[y * w + x] {
                grid[gy * gw + x / step] += 1;
            }
        }
    }
    let mut visited = vec![false; gw * gh];
    let mut out = Vec::new();
    let mut stack = Vec::new();
    for sy in 0..gh {
        for sx in 0..gw {
            let start = sy * gw + sx;
            if visited[start] || grid[start] == 0 {
                continue;
            }
            visited[start] = true;
            stack.push((sx, sy));
            let (mut min_x, mut min_y, mut max_x, mut max_y) = (sx, sy, sx, sy);
            let mut total = 0usize;
            while let Some((cx, cy)) = stack.pop() {
                total += grid[cy * gw + cx];
                min_x = min_x.min(cx);
                min_y = min_y.min(cy);
                max_x = max_x.max(cx);
                max_y = max_y.max(cy);
                for dy in -1isize..=1 {
                    for dx in -1isize..=1 {
                        let nx = cx as isize + dx;
                        let ny = cy as isize + dy;
                        if nx >= 0 && ny >= 0 && (nx as usize) < gw && (ny as usize) < gh {
                            let ni = ny as usize * gw + nx as usize;
                            if !visited[ni] && grid[ni] > 0 {
                                visited[ni] = true;
                                stack.push((nx as usize, ny as usize));
                            }
                        }
                    }
                }
            }
            let x0 = min_x * step;
            let y0 = min_y * step;
            let x1 = ((max_x + 1) * step).min(w);
            let y1 = ((max_y + 1) * step).min(h);
            let area = ((x1 - x0) * (y1 - y0)).max(1);
            if total >= 12 {
                let cr = (total as f64 / area as f64).min(1.0);
                out.push(SealCandidate {
                    bbox: [x0, y0, x1, y1],
                    chromatic_pixels: total,
                    chromatic_ratio: cr,
                    confidence: (0.55 + 0.45 * cr.min(0.6) / 0.6).min(0.99),
                });
            }
        }
    }
    out
}

/// Fast morphological closing on grayscale image using an elliptical structuring element.
fn morph_close_ellipse(img: &GrayImage, radius: usize) -> GrayImage {
    let w = img.width;
    let h = img.height;
    let r2 = (radius * radius) as isize;
    let mut offsets = Vec::new();
    for dy in -(radius as isize)..=(radius as isize) {
        for dx in -(radius as isize)..=(radius as isize) {
            if dx * dx + dy * dy <= r2 {
                offsets.push((dx, dy));
            }
        }
    }
    let mut dilated = vec![0u8; w * h];
    for y in 0..h {
        for x in 0..w {
            let mut m = 0u8;
            for &(dx, dy) in &offsets {
                let nx = (x as isize + dx).clamp(0, w as isize - 1) as usize;
                let ny = (y as isize + dy).clamp(0, h as isize - 1) as usize;
                m = m.max(img.data[ny * w + nx]);
            }
            dilated[y * w + x] = m;
        }
    }
    let mut closed = vec![255u8; w * h];
    for y in 0..h {
        for x in 0..w {
            let mut m = 255u8;
            for &(dx, dy) in &offsets {
                let nx = (x as isize + dx).clamp(0, w as isize - 1) as usize;
                let ny = (y as isize + dy).clamp(0, h as isize - 1) as usize;
                m = m.min(dilated[ny * w + nx]);
            }
            closed[y * w + x] = m;
        }
    }
    GrayImage {
        width: w,
        height: h,
        data: closed,
    }
}

/// Estimate smooth background `BG` corresponding to a `35x35` elliptical closing.
pub fn estimate_background_ellipse(gray: &GrayImage) -> GrayImage {
    let scale = if gray.width.max(gray.height) > 640 {
        8
    } else if gray.width.max(gray.height) > 256 {
        4
    } else {
        1
    };
    let sw = gray.width.div_ceil(scale);
    let sh = gray.height.div_ceil(scale);
    let small = box_area_downscale_gray(gray, sw, sh);
    let radius = (17 / scale).max(2);
    let closed = morph_close_ellipse(&small, radius);
    if scale == 1 {
        return closed;
    }
    let mut out = vec![255u8; gray.width * gray.height];
    let sx = (closed.width - 1).max(1) as f64 / (gray.width - 1).max(1) as f64;
    let sy = (closed.height - 1).max(1) as f64 / (gray.height - 1).max(1) as f64;
    for y in 0..gray.height {
        let fy = y as f64 * sy;
        let y0 = (fy.floor() as usize).min(closed.height - 1);
        let y1 = (y0 + 1).min(closed.height - 1);
        let ty = fy - y0 as f64;
        let row = y * gray.width;
        for x in 0..gray.width {
            let fx = x as f64 * sx;
            let x0 = (fx.floor() as usize).min(closed.width - 1);
            let x1 = (x0 + 1).min(closed.width - 1);
            let tx = fx - x0 as f64;
            let v00 = closed.get(x0, y0) as f64;
            let v10 = closed.get(x1, y0) as f64;
            let v01 = closed.get(x0, y1) as f64;
            let v11 = closed.get(x1, y1) as f64;
            let top = v00 + (v10 - v00) * tx;
            let bot = v01 + (v11 - v01) * tx;
            out[row + x] = (top + (bot - top) * ty).round().clamp(1.0, 255.0) as u8;
        }
    }
    GrayImage {
        width: gray.width,
        height: gray.height,
        data: out,
    }
}

/// Rank-2 NNDSVD-style color-ink separation fallback in optical-density space for dense dark-blue stamps.
fn nmf_separate_dark_blue_pixel(r: f64, g: f64, b: f64) -> u8 {
    let od_r = -((r.max(1.0)) / 255.0).ln();
    let od_g = -((g.max(1.0)) / 255.0).ln();
    let od_b = -((b.max(1.0)) / 255.0).ln();
    // Neutral black ink axis vs. blue/cyan stamp axis (normalized non-negative basis).
    let inv_s3 = 1.0 / 3.0f64.sqrt();
    let w_ink = [inv_s3, inv_s3, inv_s3];
    let w_stamp = [0.76f64, 0.56f64, 0.14f64];
    let sn = (w_stamp[0] * w_stamp[0] + w_stamp[1] * w_stamp[1] + w_stamp[2] * w_stamp[2]).sqrt();
    let s = [w_stamp[0] / sn, w_stamp[1] / sn, w_stamp[2] / sn];
    // 2x2 least-squares projection (non-negative clamping).
    let a11 = 1.0;
    let a12 = w_ink[0] * s[0] + w_ink[1] * s[1] + w_ink[2] * s[2];
    let a22 = 1.0;
    let b1 = w_ink[0] * od_r + w_ink[1] * od_g + w_ink[2] * od_b;
    let b2 = s[0] * od_r + s[1] * od_g + s[2] * od_b;
    let det = a11 * a22 - a12 * a12;
    let h_ink = if det > 1e-6 {
        ((b1 * a22 - b2 * a12) / det).max(0.0)
    } else {
        b1.max(0.0)
    };
    let clean_od = (h_ink * inv_s3).max(0.0);
    (255.0 * (-clean_od).exp()).round().clamp(0.0, 255.0) as u8
}

/// Branch B: Beer–Lambert `MaxRGB` stamp suppression, local NMF fallback, and soft 8-bit `I_norm`.
pub fn run_branch_b(rgb: &RgbImage, branch_a: &BranchAOutput) -> BranchBOutput {
    let n = rgb.width * rgb.height;
    let mut clean = vec![255u8; n];
    let mut stamp_suppressed = false;
    let mut nmf_applied = false;
    let mut bg_sample_gray = Vec::with_capacity(n);
    for (i, px) in rgb.data.as_chunks::<3>().0.iter().enumerate() {
        let r = px[0];
        let g = px[1];
        let b = px[2];
        let luma = ((77u32 * r as u32 + 150u32 * g as u32 + 29u32 * b as u32 + 128) >> 8) as u8;
        bg_sample_gray.push(luma);
        if branch_a.chromatic_mask[i] {
            stamp_suppressed = true;
            // Beer-Lambert MaxRGB removes chromatic absorption while preserving achromatic black ink.
            let max_rgb = r.max(g).max(b);
            clean[i] = max_rgb;
        } else {
            clean[i] = luma;
        }
    }
    let bg = estimate_background_ellipse(&GrayImage {
        width: rgb.width,
        height: rgb.height,
        data: bg_sample_gray,
    });
    let mut ocr_data = vec![255u8; n];
    for i in 0..n {
        let bg_v = bg.data[i].max(1) as f64;
        let mut val = clean[i];
        if branch_a.chromatic_mask[i] && (val as f64) < NMF_DARK_BLUE_RATIO * bg_v {
            let px = &rgb.data[i * 3..i * 3 + 3];
            let sep = nmf_separate_dark_blue_pixel(px[0] as f64, px[1] as f64, px[2] as f64);
            val = sep.max(val);
            nmf_applied = true;
        }
        ocr_data[i] = ((255.0 * val as f64) / bg_v).round().clamp(0.0, 255.0) as u8;
    }
    BranchBOutput {
        ocr_gray: GrayImage {
            width: rgb.width,
            height: rgb.height,
            data: ocr_data,
        },
        stamp_suppressed,
        nmf_applied,
        bg_normalized: true,
    }
}

/// NICK local binarization (`k in [-0.2, -0.1]`) strictly for ruled-line detection, NEVER for OCR.
pub fn nick_binarize_lines_only(gray: &GrayImage, window: usize, k: f64) -> GrayImage {
    let w = gray.width;
    let h = gray.height;
    let half = (window / 2).max(1);
    let k = k.clamp(-0.2, -0.1);
    let stride = w + 1;
    let mut sum = vec![0.0f64; stride * (h + 1)];
    let mut sum_sq = vec![0.0f64; stride * (h + 1)];
    for y in 0..h {
        let mut row_s = 0.0f64;
        let mut row_sq = 0.0f64;
        for x in 0..w {
            let v = gray.data[y * w + x] as f64;
            row_s += v;
            row_sq += v * v;
            sum[(y + 1) * stride + x + 1] = sum[y * stride + x + 1] + row_s;
            sum_sq[(y + 1) * stride + x + 1] = sum_sq[y * stride + x + 1] + row_sq;
        }
    }
    let mut out = vec![255u8; w * h];
    for y in 0..h {
        let y0 = y.saturating_sub(half);
        let y1 = (y + half + 1).min(h);
        for x in 0..w {
            let x0 = x.saturating_sub(half);
            let x1 = (x + half + 1).min(w);
            let np = ((x1 - x0) * (y1 - y0)) as f64;
            let s = sum[y1 * stride + x1] - sum[y0 * stride + x1] - sum[y1 * stride + x0]
                + sum[y0 * stride + x0];
            let sq = sum_sq[y1 * stride + x1] - sum_sq[y0 * stride + x1] - sum_sq[y1 * stride + x0]
                + sum_sq[y0 * stride + x0];
            let mean = s / np;
            let nick_var = ((sq - mean * mean * np) / np).max(0.0).sqrt();
            let thresh = (mean + k * nick_var).min(238.0);
            out[y * w + x] = if (gray.data[y * w + x] as f64) < thresh {
                0
            } else {
                255
            };
        }
    }
    GrayImage {
        width: w,
        height: h,
        data: out,
    }
}
