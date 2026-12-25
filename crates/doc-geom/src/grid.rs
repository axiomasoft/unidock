//! Dewarp grid mesh (`45x31`), 4-corner Jacobian validation, rollback, and `deci_mpt` + `zstd1`.

use crate::linalg::jacobian_2x2_metrics;
use anyhow::{Result, ensure};
use base64::Engine;
use base64::engine::general_purpose::STANDARD as BASE64;
use serde::{Deserialize, Serialize};

pub const DEFAULT_GRID_COLS: usize = 45;
pub const DEFAULT_GRID_ROWS: usize = 31;
pub const DEWARP_CURVATURE_GATE: f64 = 0.004;
pub const DET_RATIO_MIN: f64 = 0.35;
pub const DET_RATIO_MAX: f64 = 2.80;
pub const MAX_ANISOTROPY: f64 = 2.20;
pub const STRAIGHTNESS_RATIO_MAX: f64 = 0.75;
pub const GRID_ENCODING: &str = "local_deci_mpt_i32_delta_zstd1";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GridInterpolation {
    BilinearGrid,
    PwaTriGrid,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct GridQuality {
    pub min_det_j: f64,
    pub min_det_ratio: f64,
    pub max_det_ratio: f64,
    pub max_anisotropy: f64,
    pub straightness_ratio: f64,
    pub folded_cells: usize,
    pub passed: bool,
}

/// Forward grid mesh mapping normalized `(u, v) in [0, 1]^2` to page coordinates `(x, y)` in `pt`.
#[derive(Debug, Clone)]
pub struct GridMesh {
    pub cols: usize,
    pub rows: usize,
    pub interpolation: GridInterpolation,
    /// Row-major `rows * cols` control points in `pt`.
    pub points_pt: Vec<(f64, f64)>,
}

impl GridMesh {
    pub fn new(
        cols: usize,
        rows: usize,
        interpolation: GridInterpolation,
        points_pt: Vec<(f64, f64)>,
    ) -> Result<Self> {
        ensure!((2..=128).contains(&cols), "grid_cols_bounds");
        ensure!((2..=128).contains(&rows), "grid_rows_bounds");
        ensure!(points_pt.len() == cols * rows, "grid_points_len_mismatch");
        ensure!(
            points_pt
                .iter()
                .all(|(x, y)| x.is_finite() && y.is_finite()),
            "grid_non_finite"
        );
        Ok(Self {
            cols,
            rows,
            interpolation,
            points_pt,
        })
    }

    /// Build a regular flat grid spanning `[0, width_pt] x [0, height_pt]`.
    pub fn flat(cols: usize, rows: usize, width_pt: f64, height_pt: f64) -> Result<Self> {
        let mut pts = Vec::with_capacity(cols * rows);
        for r in 0..rows {
            let v = r as f64 / (rows - 1) as f64;
            for c in 0..cols {
                let u = c as f64 / (cols - 1) as f64;
                pts.push((u * width_pt, v * height_pt));
            }
        }
        Self::new(cols, rows, GridInterpolation::BilinearGrid, pts)
    }

    #[inline]
    pub fn at(&self, r: usize, c: usize) -> (f64, f64) {
        self.points_pt[r * self.cols + c]
    }

    /// Forward evaluation mapping `(u, v) in [0, 1]^2` to `(x, y)` in `pt`.
    pub fn forward(&self, u: f64, v: f64) -> (f64, f64) {
        let su = u.clamp(0.0, 1.0) * (self.cols - 1) as f64;
        let sv = v.clamp(0.0, 1.0) * (self.rows - 1) as f64;
        let c = (su.floor() as usize).min(self.cols - 2);
        let r = (sv.floor() as usize).min(self.rows - 2);
        let s = su - c as f64;
        let t = sv - r as f64;
        let p00 = self.at(r, c);
        let p10 = self.at(r, c + 1);
        let p11 = self.at(r + 1, c + 1);
        let p01 = self.at(r + 1, c);
        match self.interpolation {
            GridInterpolation::BilinearGrid => {
                let x = (1.0 - s) * (1.0 - t) * p00.0
                    + s * (1.0 - t) * p10.0
                    + s * t * p11.0
                    + (1.0 - s) * t * p01.0;
                let y = (1.0 - s) * (1.0 - t) * p00.1
                    + s * (1.0 - t) * p10.1
                    + s * t * p11.1
                    + (1.0 - s) * t * p01.1;
                (x, y)
            }
            GridInterpolation::PwaTriGrid => {
                if s + t <= 1.0 {
                    (
                        p00.0 + s * (p10.0 - p00.0) + t * (p01.0 - p00.0),
                        p00.1 + s * (p10.1 - p00.1) + t * (p01.1 - p00.1),
                    )
                } else {
                    let s1 = 1.0 - s;
                    let t1 = 1.0 - t;
                    (
                        p11.0 + s1 * (p01.0 - p11.0) + t1 * (p10.0 - p11.0),
                        p11.1 + s1 * (p01.1 - p11.1) + t1 * (p10.1 - p11.1),
                    )
                }
            }
        }
    }

    /// Invert `(x, y)` in `pt` back to normalized `(u, v) in [0, 1]^2`.
    pub fn inverse(&self, x: f64, y: f64) -> Result<(f64, f64)> {
        let nc = self.cols - 1;
        let nr = self.rows - 1;
        for r in 0..nr {
            for c in 0..nc {
                let p00 = self.at(r, c);
                let p10 = self.at(r, c + 1);
                let p11 = self.at(r + 1, c + 1);
                let p01 = self.at(r + 1, c);
                let min_x = p00.0.min(p10.0).min(p11.0).min(p01.0) - 1e-4;
                let max_x = p00.0.max(p10.0).max(p11.0).max(p01.0) + 1e-4;
                let min_y = p00.1.min(p10.1).min(p11.1).min(p01.1) - 1e-4;
                let max_y = p00.1.max(p10.1).max(p11.1).max(p01.1) + 1e-4;
                if x < min_x || x > max_x || y < min_y || y > max_y {
                    continue;
                }
                match self.interpolation {
                    GridInterpolation::PwaTriGrid => {
                        if let Some((s, t)) = inv_tri(p00, p10, p01, x, y)
                            && s >= -1e-9
                            && t >= -1e-9
                            && s + t <= 1.0 + 1e-9
                        {
                            return Ok((
                                (c as f64 + s.clamp(0.0, 1.0)) / nc as f64,
                                (r as f64 + t.clamp(0.0, 1.0)) / nr as f64,
                            ));
                        }
                        if let Some((s1, t1)) = inv_tri(p11, p01, p10, x, y)
                            && s1 >= -1e-9
                            && t1 >= -1e-9
                            && s1 + t1 <= 1.0 + 1e-9
                        {
                            let s = (1.0 - s1).clamp(0.0, 1.0);
                            let t = (1.0 - t1).clamp(0.0, 1.0);
                            return Ok(((c as f64 + s) / nc as f64, (r as f64 + t) / nr as f64));
                        }
                    }
                    GridInterpolation::BilinearGrid => {
                        if let Some((s, t)) = inv_bilinear_newton(p00, p10, p11, p01, x, y) {
                            return Ok(((c as f64 + s) / nc as f64, (r as f64 + t) / nr as f64));
                        }
                    }
                }
            }
        }
        anyhow::bail!("grid_inverse_outside_mesh")
    }

    /// Median relative bow curvature `med(kappa_max / L)` across interior mesh rows.
    pub fn median_relative_curvature(&self) -> f64 {
        let mut ratios = Vec::with_capacity(self.rows);
        for r in 0..self.rows {
            let p0 = self.at(r, 0);
            let p1 = self.at(r, self.cols - 1);
            let dx = p1.0 - p0.0;
            let dy = p1.1 - p0.1;
            let len = dx.hypot(dy);
            if len < 1e-6 {
                continue;
            }
            let max_dev = (1..self.cols - 1)
                .map(|c| {
                    let p = self.at(r, c);
                    ((p.0 - p0.0) * dy - (p.1 - p0.1) * dx).abs() / len
                })
                .fold(0.0f64, f64::max);
            ratios.push(max_dev / len);
        }
        median(&mut ratios)
    }

    /// Evaluate 4-corner Jacobian health across all `(cols-1)*(rows-1)` cells (`5280` for `45x31`).
    pub fn validate_quality(&self, straightness_ratio: f64) -> GridQuality {
        let nc = self.cols - 1;
        let nr = self.rows - 1;
        let mut dets = Vec::with_capacity(nc * nr * 4);
        let mut max_aniso = 1.0f64;
        let mut min_det = f64::INFINITY;
        let mut folded_cells = 0usize;
        let corners = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)];
        for r in 0..nr {
            for c in 0..nc {
                let p00 = self.at(r, c);
                let p10 = self.at(r, c + 1);
                let p11 = self.at(r + 1, c + 1);
                let p01 = self.at(r + 1, c);
                let mut cell_folded = false;
                for (s, t) in corners {
                    let dx_ds = (1.0 - t) * (p10.0 - p00.0) + t * (p11.0 - p01.0);
                    let dy_ds = (1.0 - t) * (p10.1 - p00.1) + t * (p11.1 - p01.1);
                    let dx_dt = (1.0 - s) * (p01.0 - p00.0) + s * (p11.0 - p10.0);
                    let dy_dt = (1.0 - s) * (p01.1 - p00.1) + s * (p11.1 - p10.1);
                    let (det, _, aniso) = jacobian_2x2_metrics([[dx_ds, dx_dt], [dy_ds, dy_dt]]);
                    dets.push(det);
                    min_det = min_det.min(det);
                    if det <= 0.0 || !det.is_finite() {
                        cell_folded = true;
                    }
                    if aniso.is_finite() {
                        max_aniso = max_aniso.max(aniso);
                    } else {
                        max_aniso = f64::INFINITY;
                    }
                }
                if cell_folded {
                    folded_cells += 1;
                }
            }
        }
        let med_det = median(&mut dets);
        let (min_det_ratio, max_det_ratio) = if med_det > 1e-12 {
            (
                dets.iter().copied().fold(f64::INFINITY, f64::min) / med_det,
                dets.iter().copied().fold(f64::NEG_INFINITY, f64::max) / med_det,
            )
        } else {
            (0.0, f64::INFINITY)
        };
        let passed = folded_cells == 0
            && min_det > 0.0
            && min_det_ratio >= DET_RATIO_MIN
            && max_det_ratio <= DET_RATIO_MAX
            && max_aniso <= MAX_ANISOTROPY
            && straightness_ratio <= STRAIGHTNESS_RATIO_MAX;
        GridQuality {
            min_det_j: min_det,
            min_det_ratio,
            max_det_ratio,
            max_anisotropy: max_aniso,
            straightness_ratio,
            folded_cells,
            passed,
        }
    }

    /// Encode control points as 2D-delta `local_deci_mpt_i32` (`0.1 mpt`) + `zstd1` + base64.
    pub fn encode_deci_mpt_zstd1(&self) -> Result<EncodedGrid> {
        let origin_x = (self.points_pt[0].0 * 10_000.0).round() as i64;
        let origin_y = (self.points_pt[0].1 * 10_000.0).round() as i64;
        let mut raw = Vec::with_capacity(self.cols * self.rows * 8);
        let mut prev_row = vec![(0i32, 0i32); self.cols];
        for r in 0..self.rows {
            let mut left = (0i32, 0i32);
            for c in 0..self.cols {
                let p = self.at(r, c);
                let qx = ((p.0 * 10_000.0).round() as i64 - origin_x) as i32;
                let qy = ((p.1 * 10_000.0).round() as i64 - origin_y) as i32;
                let pred = if r == 0 && c == 0 {
                    (0, 0)
                } else if r == 0 {
                    left
                } else if c == 0 {
                    prev_row[c]
                } else {
                    (
                        prev_row[c]
                            .0
                            .wrapping_add(left.0)
                            .wrapping_sub(prev_row[c - 1].0),
                        prev_row[c]
                            .1
                            .wrapping_add(left.1)
                            .wrapping_sub(prev_row[c - 1].1),
                    )
                };
                let dx = qx.wrapping_sub(pred.0);
                let dy = qy.wrapping_sub(pred.1);
                raw.extend_from_slice(&dx.to_le_bytes());
                raw.extend_from_slice(&dy.to_le_bytes());
                left = (qx, qy);
                prev_row[c] = (qx, qy);
            }
        }
        let compressed = zstd::bulk::compress(&raw, 3)?;
        let uncompressed_bytes = raw.len();
        let compressed_bytes = compressed.len();
        Ok(EncodedGrid {
            origin_deci_mpt: [origin_x, origin_y],
            grid_b64: BASE64.encode(compressed),
            uncompressed_bytes,
            compressed_bytes,
        })
    }

    /// Decode `local_deci_mpt_i32_delta_zstd1` back into a `GridMesh`.
    pub fn decode_deci_mpt_zstd1(
        cols: usize,
        rows: usize,
        interpolation: GridInterpolation,
        origin_deci_mpt: [i64; 2],
        grid_b64: &str,
        uncompressed_bytes: usize,
    ) -> Result<Self> {
        let expected = cols * rows * 8;
        ensure!(uncompressed_bytes == expected, "grid_size_mismatch");
        let packed = BASE64.decode(grid_b64)?;
        let raw = zstd::bulk::decompress(&packed, expected)?;
        ensure!(raw.len() == expected, "grid_decompressed_len_mismatch");
        let mut pts = Vec::with_capacity(cols * rows);
        let mut prev_row = vec![(0i32, 0i32); cols];
        let mut idx = 0usize;
        for r in 0..rows {
            let mut left = (0i32, 0i32);
            for c in 0..cols {
                let dx = i32::from_le_bytes(raw[idx..idx + 4].try_into()?);
                let dy = i32::from_le_bytes(raw[idx + 4..idx + 8].try_into()?);
                idx += 8;
                let pred = if r == 0 && c == 0 {
                    (0, 0)
                } else if r == 0 {
                    left
                } else if c == 0 {
                    prev_row[c]
                } else {
                    (
                        prev_row[c]
                            .0
                            .wrapping_add(left.0)
                            .wrapping_sub(prev_row[c - 1].0),
                        prev_row[c]
                            .1
                            .wrapping_add(left.1)
                            .wrapping_sub(prev_row[c - 1].1),
                    )
                };
                let qx = pred.0.wrapping_add(dx);
                let qy = pred.1.wrapping_add(dy);
                left = (qx, qy);
                prev_row[c] = (qx, qy);
                pts.push((
                    (origin_deci_mpt[0] + qx as i64) as f64 / 10_000.0,
                    (origin_deci_mpt[1] + qy as i64) as f64 / 10_000.0,
                ));
            }
        }
        Self::new(cols, rows, interpolation, pts)
    }
}

#[derive(Debug, Clone)]
pub struct EncodedGrid {
    pub origin_deci_mpt: [i64; 2],
    pub grid_b64: String,
    pub uncompressed_bytes: usize,
    pub compressed_bytes: usize,
}

fn inv_tri(a: (f64, f64), b: (f64, f64), c: (f64, f64), x: f64, y: f64) -> Option<(f64, f64)> {
    let v0x = b.0 - a.0;
    let v0y = b.1 - a.1;
    let v1x = c.0 - a.0;
    let v1y = c.1 - a.1;
    let det = v0x * v1y - v1x * v0y;
    if det.abs() < 1e-14 {
        return None;
    }
    let rx = x - a.0;
    let ry = y - a.1;
    let s = (rx * v1y - v1x * ry) / det;
    let t = (v0x * ry - rx * v0y) / det;
    Some((s, t))
}

fn inv_bilinear_newton(
    p00: (f64, f64),
    p10: (f64, f64),
    p11: (f64, f64),
    p01: (f64, f64),
    tx: f64,
    ty: f64,
) -> Option<(f64, f64)> {
    let mut s = 0.5f64;
    let mut t = 0.5f64;
    for _ in 0..24 {
        let fx = (1.0 - s) * (1.0 - t) * p00.0
            + s * (1.0 - t) * p10.0
            + s * t * p11.0
            + (1.0 - s) * t * p01.0
            - tx;
        let fy = (1.0 - s) * (1.0 - t) * p00.1
            + s * (1.0 - t) * p10.1
            + s * t * p11.1
            + (1.0 - s) * t * p01.1
            - ty;
        if fx.hypot(fy) < 1e-9 {
            return if (-1e-6..=1.0 + 1e-6).contains(&s) && (-1e-6..=1.0 + 1e-6).contains(&t) {
                Some((s.clamp(0.0, 1.0), t.clamp(0.0, 1.0)))
            } else {
                None
            };
        }
        let j00 = (1.0 - t) * (p10.0 - p00.0) + t * (p11.0 - p01.0);
        let j01 = (1.0 - s) * (p01.0 - p00.0) + s * (p11.0 - p10.0);
        let j10 = (1.0 - t) * (p10.1 - p00.1) + t * (p11.1 - p01.1);
        let j11 = (1.0 - s) * (p01.1 - p00.1) + s * (p11.1 - p10.1);
        let det = j00 * j11 - j01 * j10;
        if det.abs() < 1e-14 {
            return None;
        }
        let ds = (fx * j11 - j01 * fy) / det;
        let dt = (j00 * fy - fx * j10) / det;
        s -= ds.clamp(-0.5, 0.5);
        t -= dt.clamp(-0.5, 0.5);
    }
    None
}

fn median(values: &mut [f64]) -> f64 {
    if values.is_empty() {
        return 0.0;
    }
    values.sort_by(f64::total_cmp);
    let mid = values.len() / 2;
    if values.len() % 2 == 1 {
        values[mid]
    } else {
        0.5 * (values[mid - 1] + values[mid])
    }
}
