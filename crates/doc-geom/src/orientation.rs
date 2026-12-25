//! `SO(2)` Step 2: 4-signal quadrant arbitration and 3-level mixed orientation.

use crate::remap::GrayImage;

pub const ORIENTATION_MARGIN_MIN: f64 = 0.35;
pub const ORIENTATION_VOLUME_LOCK: f64 = 0.60;
pub const GAP_ORIENTATION_AMBIGUOUS: &str = "orientation_ambiguous";
pub const QUADRANTS: [u16; 4] = [0, 90, 180, 270];

#[derive(Debug, Clone)]
pub struct QuadrantDecision {
    pub quadrant_cw: Option<u16>,
    pub probabilities: [f64; 4],
    pub margin_delta_p: f64,
    pub ambiguous: bool,
    pub volume_consensus_applied: bool,
    pub gap: Option<String>,
}

/// 4-signal quadrant arbitration strictly after deskew:
/// 1) 4-view equivariance model probs (`PP-LCNet_x1_0_doc_ori`),
/// 2) connected-component glyph NN-vector anisotropy (`6..48 px`),
/// 3) PDF `/Rotate` prior & volume consensus (never overrides `delta_p >= 0.60`),
/// 4) fail-closed `orientation_ambiguous` when `delta_p < 0.35`.
pub fn arbitrate_quadrant(
    four_view_probs: [f64; 4],
    anisotropy_probs: [f64; 4],
    pdf_rotate_hint_cw: Option<u16>,
    volume_consensus_cw: Option<u16>,
) -> QuadrantDecision {
    let model = normalize4(four_view_probs);
    let (m_best, m_margin) = top_and_margin(&model);
    let mut combined = [0.0f64; 4];
    for i in 0..4 {
        combined[i] = 0.80 * model[i] + 0.20 * anisotropy_probs[i].max(0.0);
    }
    let mut volume_applied = false;
    // Strong single-page signal (`>= 0.60`) cannot be overridden by volume consensus.
    if m_margin < ORIENTATION_VOLUME_LOCK {
        if let Some(hint) = pdf_rotate_hint_cw
            && let Some(idx) = QUADRANTS.iter().position(|&q| q == hint % 360)
        {
            combined[idx] += 0.05;
        }
        if let Some(vol) = volume_consensus_cw
            && let Some(idx) = QUADRANTS.iter().position(|&q| q == vol % 360)
        {
            combined[idx] += 0.12;
            volume_applied = true;
        }
    }
    let norm = normalize4(combined);
    let (best_idx, margin) = top_and_margin(&norm);
    // Use stronger margin when single-page model decisively wins.
    let eff_idx = if m_margin >= ORIENTATION_VOLUME_LOCK {
        m_best
    } else {
        best_idx
    };
    let eff_margin = if m_margin >= ORIENTATION_VOLUME_LOCK {
        m_margin
    } else {
        margin
    };
    if eff_margin < ORIENTATION_MARGIN_MIN {
        return QuadrantDecision {
            quadrant_cw: None,
            probabilities: norm,
            margin_delta_p: eff_margin,
            ambiguous: true,
            volume_consensus_applied: volume_applied,
            gap: Some(GAP_ORIENTATION_AMBIGUOUS.to_string()),
        };
    }
    QuadrantDecision {
        quadrant_cw: Some(QUADRANTS[eff_idx]),
        probabilities: norm,
        margin_delta_p: eff_margin,
        ambiguous: false,
        volume_consensus_applied: volume_applied,
        gap: None,
    }
}

/// Measure horizontal vs vertical glyph nearest-neighbor anisotropy on components `6..48 px`.
pub fn glyph_nn_anisotropy_probs(gray: &GrayImage) -> [f64; 4] {
    let w = gray.width;
    let h = gray.height;
    let mut visited = vec![false; w * h];
    let mut centroids: Vec<(f64, f64)> = Vec::new();
    let mut stack = Vec::new();
    for y in 0..h {
        for x in 0..w {
            let i = y * w + x;
            if visited[i] || gray.data[i] >= 180 {
                continue;
            }
            visited[i] = true;
            stack.push((x, y));
            let (mut min_x, mut min_y, mut max_x, mut max_y) = (x, y, x, y);
            let mut count = 0usize;
            while let Some((cx, cy)) = stack.pop() {
                count += 1;
                min_x = min_x.min(cx);
                min_y = min_y.min(cy);
                max_x = max_x.max(cx);
                max_y = max_y.max(cy);
                if count > 4096 {
                    continue;
                }
                for (nx, ny) in [
                    (cx.saturating_sub(1), cy),
                    ((cx + 1).min(w - 1), cy),
                    (cx, cy.saturating_sub(1)),
                    (cx, (cy + 1).min(h - 1)),
                ] {
                    let ni = ny * w + nx;
                    if !visited[ni] && gray.data[ni] < 180 {
                        visited[ni] = true;
                        stack.push((nx, ny));
                    }
                }
            }
            let bw = max_x - min_x + 1;
            let bh = max_y - min_y + 1;
            if (6..=48).contains(&bw) && (6..=48).contains(&bh) && count >= 12 {
                centroids.push((0.5 * (min_x + max_x) as f64, 0.5 * (min_y + max_y) as f64));
                if centroids.len() >= 1024 {
                    break;
                }
            }
        }
        if centroids.len() >= 1024 {
            break;
        }
    }
    if centroids.len() < 4 {
        return [0.25; 4];
    }
    let mut horiz = 0usize;
    let mut vert = 0usize;
    for (i, &(x0, y0)) in centroids.iter().enumerate() {
        let mut best_d2 = f64::INFINITY;
        let mut best_dx = 0.0;
        let mut best_dy = 0.0;
        for (j, &(x1, y1)) in centroids.iter().enumerate() {
            if i == j {
                continue;
            }
            let dx = x1 - x0;
            let dy = y1 - y0;
            let d2 = dx * dx + dy * dy;
            if d2 < best_d2 && d2 > 4.0 {
                best_d2 = d2;
                best_dx = dx.abs();
                best_dy = dy.abs();
            }
        }
        if best_dx > best_dy * 1.15 {
            horiz += 1;
        } else if best_dy > best_dx * 1.15 {
            vert += 1;
        }
    }
    let total = (horiz + vert).max(1) as f64;
    let ph = (horiz as f64 / total) * 0.5;
    let pv = (vert as f64 / total) * 0.5;
    [ph, pv, ph, pv]
}

/// 3-level mixed-orientation cell header classifier (geometry + projection variance + prior).
pub fn classify_header_axis_cw(
    crop: &GrayImage,
    vertical_prior_cw: u16,
    textline_flip_180: bool,
) -> u16 {
    let w = crop.width.max(1);
    let h = crop.height.max(1);
    let aspect = h as f64 / w as f64;
    let mut row_proj = vec![0.0f64; h];
    let mut col_proj = vec![0.0f64; w];
    for (y, rp) in row_proj.iter_mut().enumerate().take(h) {
        for (x, cp) in col_proj.iter_mut().enumerate().take(w) {
            let ink = (255 - crop.get(x, y)) as f64;
            *rp += ink;
            *cp += ink;
        }
    }
    let row_var = variance(&row_proj) / (w as f64 * w as f64);
    let col_var = variance(&col_proj) / (h as f64 * h as f64);
    let is_vertical = (aspect >= 1.8 && col_var >= row_var * 0.85) || col_var > row_var * 1.6;
    let base = if is_vertical {
        vertical_prior_cw % 360
    } else {
        0
    };
    if textline_flip_180 {
        (base + 180) % 360
    } else {
        base
    }
}

fn variance(vals: &[f64]) -> f64 {
    if vals.len() <= 1 {
        return 0.0;
    }
    let mean = vals.iter().sum::<f64>() / vals.len() as f64;
    vals.iter().map(|v| (v - mean) * (v - mean)).sum::<f64>() / vals.len() as f64
}

fn normalize4(v: [f64; 4]) -> [f64; 4] {
    let s: f64 = v.iter().map(|x| x.max(0.0)).sum();
    if s <= 1e-12 {
        return [0.25; 4];
    }
    [
        v[0].max(0.0) / s,
        v[1].max(0.0) / s,
        v[2].max(0.0) / s,
        v[3].max(0.0) / s,
    ]
}

fn top_and_margin(probs: &[f64; 4]) -> (usize, f64) {
    let mut order = [0usize, 1, 2, 3];
    order.sort_by(|&a, &b| probs[b].total_cmp(&probs[a]));
    (order[0], probs[order[0]] - probs[order[1]])
}
