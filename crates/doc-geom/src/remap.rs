//! Two-branch RGB/Gray image buffers, `Box/Area` downscale, and single-pass Mitchell–Netravali remap.

use crate::linalg::Affine2D;
use crate::transform::TransformDag;
use anyhow::Result;

/// Crop upscale threshold (median glyph cap height in pixels).
pub const CROP_UPSCALE_CAP_PX: f64 = 22.0;
/// Target glyph cap height after crop upscale (`28..32 px`).
pub const CROP_UPSCALE_TARGET_PX: f64 = 30.0;
/// White border added after crop upscale (`10..12 px`).
pub const CROP_WHITE_BORDER_PX: usize = 12;
/// Vector PDF re-render trigger threshold (median cap height in points).
pub const VECTOR_RERENDER_CAP_PT: f64 = 8.0;
/// Target DPI for small vector PDF re-render.
pub const VECTOR_RERENDER_DPI: u32 = 400;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RgbImage {
    pub width: usize,
    pub height: usize,
    pub data: Vec<u8>,
}

impl RgbImage {
    pub fn filled(width: usize, height: usize, rgb: [u8; 3]) -> Self {
        let mut data = Vec::with_capacity(width * height * 3);
        for _ in 0..(width * height) {
            data.extend_from_slice(&rgb);
        }
        Self {
            width,
            height,
            data,
        }
    }

    pub fn from_raw(width: usize, height: usize, data: Vec<u8>) -> Result<Self> {
        anyhow::ensure!(data.len() == width * height * 3, "rgb_len_mismatch");
        Ok(Self {
            width,
            height,
            data,
        })
    }

    #[inline]
    pub fn get(&self, x: usize, y: usize) -> [u8; 3] {
        let i = (y * self.width + x) * 3;
        [self.data[i], self.data[i + 1], self.data[i + 2]]
    }

    #[inline]
    pub fn set(&mut self, x: usize, y: usize, rgb: [u8; 3]) {
        let i = (y * self.width + x) * 3;
        self.data[i] = rgb[0];
        self.data[i + 1] = rgb[1];
        self.data[i + 2] = rgb[2];
    }

    pub fn to_luma(&self) -> GrayImage {
        let n = self.width * self.height;
        let mut data = Vec::with_capacity(n);
        for px in self.data.as_chunks::<3>().0 {
            let y =
                (77u32 * px[0] as u32 + 150u32 * px[1] as u32 + 29u32 * px[2] as u32 + 128) >> 8;
            data.push(y as u8);
        }
        GrayImage {
            width: self.width,
            height: self.height,
            data,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GrayImage {
    pub width: usize,
    pub height: usize,
    pub data: Vec<u8>,
}

impl GrayImage {
    pub fn filled(width: usize, height: usize, v: u8) -> Self {
        Self {
            width,
            height,
            data: vec![v; width * height],
        }
    }

    pub fn from_raw(width: usize, height: usize, data: Vec<u8>) -> Result<Self> {
        anyhow::ensure!(data.len() == width * height, "gray_len_mismatch");
        Ok(Self {
            width,
            height,
            data,
        })
    }

    #[inline]
    pub fn get(&self, x: usize, y: usize) -> u8 {
        self.data[y * self.width + x]
    }

    #[inline]
    pub fn set(&mut self, x: usize, y: usize, v: u8) {
        self.data[y * self.width + x] = v;
    }
}

/// Mitchell–Netravali cubic filter weight (`B = 1/3, C = 1/3`).
#[inline]
pub fn mitchell_netravali_weight(x: f64) -> f64 {
    let ax = x.abs();
    if ax < 1.0 {
        ((7.0 / 6.0) * ax - 2.0) * ax * ax + 8.0 / 9.0
    } else if ax < 2.0 {
        ((-7.0 / 18.0) * ax + 2.0) * ax * ax - (10.0 / 3.0) * ax + 16.0 / 9.0
    } else {
        0.0
    }
}

const LUT_SIZE: usize = 512;

fn build_mn_lut() -> [[f32; 4]; LUT_SIZE] {
    let mut lut = [[0.0f32; 4]; LUT_SIZE];
    for (i, slot) in lut.iter_mut().enumerate() {
        let f = i as f64 / LUT_SIZE as f64;
        let w0 = mitchell_netravali_weight(-1.0 - f);
        let w1 = mitchell_netravali_weight(-f);
        let w2 = mitchell_netravali_weight(1.0 - f);
        let w3 = mitchell_netravali_weight(2.0 - f);
        let sum = w0 + w1 + w2 + w3;
        *slot = [
            (w0 / sum) as f32,
            (w1 / sum) as f32,
            (w2 / sum) as f32,
            (w3 / sum) as f32,
        ];
    }
    lut
}

/// Fast `Box/Area` pyramid downscale for grayscale images.
pub fn box_area_downscale_gray(src: &GrayImage, dst_w: usize, dst_h: usize) -> GrayImage {
    let dst_w = dst_w.max(1);
    let dst_h = dst_h.max(1);
    if dst_w >= src.width && dst_h >= src.height {
        return src.clone();
    }
    let sx = src.width as f64 / dst_w as f64;
    let sy = src.height as f64 / dst_h as f64;
    let mut out = vec![0u8; dst_w * dst_h];
    for dy in 0..dst_h {
        let y0 = (dy as f64 * sy) as usize;
        let y1 = (((dy + 1) as f64 * sy).ceil() as usize).min(src.height);
        for dx in 0..dst_w {
            let x0 = (dx as f64 * sx) as usize;
            let x1 = (((dx + 1) as f64 * sx).ceil() as usize).min(src.width);
            let mut sum = 0u32;
            let mut cnt = 0u32;
            for y in y0..y1 {
                let row = y * src.width;
                for x in x0..x1 {
                    sum += src.data[row + x] as u32;
                    cnt += 1;
                }
            }
            out[dy * dst_w + dx] = sum.checked_div(cnt).unwrap_or(255) as u8;
        }
    }
    GrayImage {
        width: dst_w,
        height: dst_h,
        data: out,
    }
}

/// Bilinear resize for arbitrary target dimensions (used for small FFT inputs).
pub fn resize_bilinear_gray(src: &GrayImage, dst_w: usize, dst_h: usize) -> GrayImage {
    let dst_w = dst_w.max(1);
    let dst_h = dst_h.max(1);
    if dst_w < src.width && dst_h < src.height {
        return box_area_downscale_gray(src, dst_w, dst_h);
    }
    let mut out = vec![255u8; dst_w * dst_h];
    let sx = (src.width - 1).max(1) as f64 / (dst_w - 1).max(1) as f64;
    let sy = (src.height - 1).max(1) as f64 / (dst_h - 1).max(1) as f64;
    for dy in 0..dst_h {
        let fy = dy as f64 * sy;
        let y0 = (fy.floor() as usize).min(src.height - 1);
        let y1 = (y0 + 1).min(src.height - 1);
        let ty = fy - y0 as f64;
        let row = dy * dst_w;
        for dx in 0..dst_w {
            let fx = dx as f64 * sx;
            let x0 = (fx.floor() as usize).min(src.width - 1);
            let x1 = (x0 + 1).min(src.width - 1);
            let tx = fx - x0 as f64;
            let v00 = src.get(x0, y0) as f64;
            let v10 = src.get(x1, y0) as f64;
            let v01 = src.get(x0, y1) as f64;
            let v11 = src.get(x1, y1) as f64;
            let top = v00 + (v10 - v00) * tx;
            let bot = v01 + (v11 - v01) * tx;
            out[row + dx] = (top + (bot - top) * ty).round().clamp(0.0, 255.0) as u8;
        }
    }
    GrayImage {
        width: dst_w,
        height: dst_h,
        data: out,
    }
}

/// Fast `Box/Area` pyramid downscale for RGB images.
pub fn box_area_downscale_rgb(src: &RgbImage, dst_w: usize, dst_h: usize) -> RgbImage {
    let dst_w = dst_w.max(1);
    let dst_h = dst_h.max(1);
    if dst_w >= src.width && dst_h >= src.height {
        return src.clone();
    }
    let sx = src.width as f64 / dst_w as f64;
    let sy = src.height as f64 / dst_h as f64;
    let mut out = vec![0u8; dst_w * dst_h * 3];
    for dy in 0..dst_h {
        let y0 = (dy as f64 * sy) as usize;
        let y1 = (((dy + 1) as f64 * sy).ceil() as usize).min(src.height);
        for dx in 0..dst_w {
            let x0 = (dx as f64 * sx) as usize;
            let x1 = (((dx + 1) as f64 * sx).ceil() as usize).min(src.width);
            let mut r = 0u32;
            let mut g = 0u32;
            let mut b = 0u32;
            let mut cnt = 0u32;
            for y in y0..y1 {
                let row = y * src.width * 3;
                for x in x0..x1 {
                    let i = row + x * 3;
                    r += src.data[i] as u32;
                    g += src.data[i + 1] as u32;
                    b += src.data[i + 2] as u32;
                    cnt += 1;
                }
            }
            let o = (dy * dst_w + dx) * 3;
            out[o] = r.checked_div(cnt).unwrap_or(0) as u8;
            out[o + 1] = g.checked_div(cnt).unwrap_or(0) as u8;
            out[o + 2] = b.checked_div(cnt).unwrap_or(0) as u8;
        }
    }
    RgbImage {
        width: dst_w,
        height: dst_h,
        data: out,
    }
}

#[inline]
fn sample_gray_mn(src: &GrayImage, x: f64, y: f64, lut: &[[f32; 4]; LUT_SIZE]) -> u8 {
    let w = src.width as isize;
    let h = src.height as isize;
    if x < -0.5 || y < -0.5 || x > (w - 1) as f64 + 0.5 || y > (h - 1) as f64 + 0.5 {
        return 255;
    }
    let xi = x.floor();
    let yi = y.floor();
    let fx = ((x - xi) * LUT_SIZE as f64) as usize;
    let fy = ((y - yi) * LUT_SIZE as f64) as usize;
    let wx = lut[fx.min(LUT_SIZE - 1)];
    let wy = lut[fy.min(LUT_SIZE - 1)];
    let ix0 = xi as isize;
    let iy0 = yi as isize;
    if ix0 >= 1 && iy0 >= 1 && ix0 + 2 < w && iy0 + 2 < h {
        let mut acc = 0.0f32;
        for (ky, &wyy) in wy.iter().enumerate() {
            let row = (iy0 - 1 + ky as isize) as usize * src.width;
            let base = row + (ix0 - 1) as usize;
            let line = wx[0] * src.data[base] as f32
                + wx[1] * src.data[base + 1] as f32
                + wx[2] * src.data[base + 2] as f32
                + wx[3] * src.data[base + 3] as f32;
            acc += wyy * line;
        }
        return acc.round().clamp(0.0, 255.0) as u8;
    }
    let mut acc = 0.0f32;
    for (ky, &wyy) in wy.iter().enumerate() {
        let sy = (iy0 - 1 + ky as isize).clamp(0, h - 1) as usize;
        let row = sy * src.width;
        let mut line = 0.0f32;
        for (kx, &wxx) in wx.iter().enumerate() {
            let sx = (ix0 - 1 + kx as isize).clamp(0, w - 1) as usize;
            line += wxx * src.data[row + sx] as f32;
        }
        acc += wyy * line;
    }
    acc.round().clamp(0.0, 255.0) as u8
}

#[inline]
fn sample_rgb_mn(src: &RgbImage, x: f64, y: f64, lut: &[[f32; 4]; LUT_SIZE]) -> [u8; 3] {
    let w = src.width as isize;
    let h = src.height as isize;
    if x < -0.5 || y < -0.5 || x > (w - 1) as f64 + 0.5 || y > (h - 1) as f64 + 0.5 {
        return [255, 255, 255];
    }
    let xi = x.floor();
    let yi = y.floor();
    let fx = ((x - xi) * LUT_SIZE as f64) as usize;
    let fy = ((y - yi) * LUT_SIZE as f64) as usize;
    let wx = lut[fx.min(LUT_SIZE - 1)];
    let wy = lut[fy.min(LUT_SIZE - 1)];
    let ix0 = xi as isize;
    let iy0 = yi as isize;
    let mut acc = [0.0f32; 3];
    for (ky, &wyy) in wy.iter().enumerate() {
        let sy = (iy0 - 1 + ky as isize).clamp(0, h - 1) as usize;
        let row = sy * src.width * 3;
        let mut lr = 0.0f32;
        let mut lg = 0.0f32;
        let mut lb = 0.0f32;
        for (kx, &wxx) in wx.iter().enumerate() {
            let sx = (ix0 - 1 + kx as isize).clamp(0, w - 1) as usize;
            let idx = row + sx * 3;
            lr += wxx * src.data[idx] as f32;
            lg += wxx * src.data[idx + 1] as f32;
            lb += wxx * src.data[idx + 2] as f32;
        }
        acc[0] += wyy * lr;
        acc[1] += wyy * lg;
        acc[2] += wyy * lb;
    }
    [
        acc[0].round().clamp(0.0, 255.0) as u8,
        acc[1].round().clamp(0.0, 255.0) as u8,
        acc[2].round().clamp(0.0, 255.0) as u8,
    ]
}

/// Single-pass fused Mitchell–Netravali inverse remap for grayscale images.
pub fn fused_remap_gray(
    src: &GrayImage,
    dag: &TransformDag,
    dst_w: usize,
    dst_h: usize,
) -> Result<GrayImage> {
    if let Some(aff) = dag.collapsed_affine() {
        if aff.is_identity() && dst_w == src.width && dst_h == src.height {
            return Ok(src.clone());
        }
        return fused_remap_gray_affine(src, &aff.inverse()?, dst_w, dst_h);
    }
    let lut = build_mn_lut();
    let mut out = vec![255u8; dst_w * dst_h];
    for dy in 0..dst_h {
        let row = dy * dst_w;
        for dx in 0..dst_w {
            if let Ok((sx, sy)) = dag.inverse_chain((dx as f64, dy as f64)) {
                out[row + dx] = sample_gray_mn(src, sx, sy, &lut);
            }
        }
    }
    Ok(GrayImage {
        width: dst_w,
        height: dst_h,
        data: out,
    })
}

/// Fast incremental Mitchell–Netravali remap for a collapsed affine inverse transform.
pub fn fused_remap_gray_affine(
    src: &GrayImage,
    inv: &Affine2D,
    dst_w: usize,
    dst_h: usize,
) -> Result<GrayImage> {
    if inv.is_identity() && dst_w == src.width && dst_h == src.height {
        return Ok(src.clone());
    }
    let lut = build_mn_lut();
    let [a, b, c, d, e, f] = inv.m;
    let mut out = vec![255u8; dst_w * dst_h];
    for dy in 0..dst_h {
        let y = dy as f64;
        let mut sx = c * y + e;
        let mut sy = d * y + f;
        let row = dy * dst_w;
        for dx in 0..dst_w {
            out[row + dx] = sample_gray_mn(src, sx, sy, &lut);
            sx += a;
            sy += b;
        }
    }
    Ok(GrayImage {
        width: dst_w,
        height: dst_h,
        data: out,
    })
}

/// Single-pass fused Mitchell–Netravali inverse remap for RGB images.
pub fn fused_remap_rgb(
    src: &RgbImage,
    dag: &TransformDag,
    dst_w: usize,
    dst_h: usize,
) -> Result<RgbImage> {
    if let Some(aff) = dag.collapsed_affine() {
        if aff.is_identity() && dst_w == src.width && dst_h == src.height {
            return Ok(src.clone());
        }
        let inv = aff.inverse()?;
        let lut = build_mn_lut();
        let [a, b, c, d, e, f] = inv.m;
        let mut out = vec![255u8; dst_w * dst_h * 3];
        for dy in 0..dst_h {
            let y = dy as f64;
            let mut sx = c * y + e;
            let mut sy = d * y + f;
            let row = dy * dst_w * 3;
            for dx in 0..dst_w {
                let rgb = sample_rgb_mn(src, sx, sy, &lut);
                let o = row + dx * 3;
                out[o] = rgb[0];
                out[o + 1] = rgb[1];
                out[o + 2] = rgb[2];
                sx += a;
                sy += b;
            }
        }
        return Ok(RgbImage {
            width: dst_w,
            height: dst_h,
            data: out,
        });
    }
    let lut = build_mn_lut();
    let mut out = vec![255u8; dst_w * dst_h * 3];
    for dy in 0..dst_h {
        let row = dy * dst_w * 3;
        for dx in 0..dst_w {
            if let Ok((sx, sy)) = dag.inverse_chain((dx as f64, dy as f64)) {
                let rgb = sample_rgb_mn(src, sx, sy, &lut);
                let o = row + dx * 3;
                out[o] = rgb[0];
                out[o + 1] = rgb[1];
                out[o + 2] = rgb[2];
            }
        }
    }
    Ok(RgbImage {
        width: dst_w,
        height: dst_h,
        data: out,
    })
}

/// Mitchell–Netravali upscale small crops (`median_cap_px < 22`) to `~30 px` + `12 px` white border.
pub fn upscale_crop_if_small(
    crop: &GrayImage,
    median_cap_px: f64,
) -> Result<(GrayImage, Affine2D)> {
    let ratio = if median_cap_px > 0.0 && median_cap_px < CROP_UPSCALE_CAP_PX {
        (CROP_UPSCALE_TARGET_PX / median_cap_px).clamp(1.0, 4.0)
    } else {
        1.0
    };
    let pad = if ratio > 1.0 { CROP_WHITE_BORDER_PX } else { 0 };
    if (ratio - 1.0).abs() < 1e-6 && pad == 0 {
        return Ok((crop.clone(), Affine2D::identity()));
    }
    let uw = ((crop.width as f64 * ratio).round() as usize).max(1);
    let uh = ((crop.height as f64 * ratio).round() as usize).max(1);
    let dst_w = uw + pad * 2;
    let dst_h = uh + pad * 2;
    let fwd = Affine2D::translation(pad as f64, pad as f64).then(&Affine2D::scale(
        uw as f64 / crop.width as f64,
        uh as f64 / crop.height as f64,
    ));
    let out = fused_remap_gray_affine(crop, &fwd.inverse()?, dst_w, dst_h)?;
    Ok((out, fwd))
}

/// Return `true` when vector PDF text requires a targeted 400 DPI re-render.
pub fn needs_vector_rerender(median_cap_pt: f64) -> bool {
    median_cap_pt > 0.0 && median_cap_pt < VECTOR_RERENDER_CAP_PT
}
