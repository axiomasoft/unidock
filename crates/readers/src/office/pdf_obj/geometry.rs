//! Page geometry, exact `f64 -> pdf_mpt` quantization, and Smart DPI / tiling planner.
use super::*;

pub(crate) const MAX_COORD_PT: f64 = 1_000_000_000.0;
pub(crate) const TARGET_CAP_HEIGHT_PX: f64 = 32.0;
pub(crate) const MIN_SMART_DPI: i64 = 150;
pub(crate) const MAX_SMART_DPI: i64 = 600;
pub(crate) const SINGLE_PASS_MAX_PIXELS: u64 = 12_000_000;
pub(crate) const TILE_SIZE_PX: u32 = 2048;
pub(crate) const TILE_OVERLAP_PX: u32 = 256;
pub(crate) const MAX_TILES_PER_PAGE: usize = 64;

fn rect_to_vec(r: Rect) -> Vec<f64> {
    vec![r.x0, r.y0, r.x1, r.y1]
}

fn inherited_rect(xref: &XRef, page: &Dict<'_>, key: &[u8]) -> Result<Option<Vec<f64>>> {
    let Some((_, obj)) = get_inherited(xref, page, key)? else {
        return Ok(None);
    };
    let Object::Array(arr) = obj else {
        bail!(Error::Ambiguous);
    };
    let mut vals = Vec::with_capacity(4);
    for item in arr.iter::<f64>() {
        vals.push(item);
    }
    ensure!(vals.len() == 4, Error::Ambiguous);
    Ok(Some(vals))
}

/// Converts PDF points to milli-points (`i64`) with rounding error `< 0.00051 pt`.
pub(crate) fn f64_to_pdf_mpt(v: f64) -> Result<i64> {
    ensure!(v.is_finite() && v.abs() <= MAX_COORD_PT, Error::Limit);
    Ok((v * 1000.0).round() as i64)
}

/// Computes bounded Smart DPI in `[150, 600]` targeting `h_cap = 32 px`.
pub(crate) fn compute_smart_dpi(min_cap_height_pt: Option<f64>) -> i64 {
    let cap_pt = min_cap_height_pt
        .filter(|v| v.is_finite() && *v > 0.25)
        .unwrap_or(7.086_614); // 2.5 mm default cap height
    let raw = TARGET_CAP_HEIGHT_PX * 72.0 / cap_pt;
    let rounded = (raw / 10.0).ceil() as i64 * 10;
    rounded.clamp(MIN_SMART_DPI, MAX_SMART_DPI)
}

/// Plans single-pass render (`<= 12 Mpx`) or `2048x2048` overlapping tiles (`overlap=256`, `<= 64`).
pub(crate) fn plan_smart_dpi_and_tiling(
    crop: &[f64],
    unit: f64,
    min_cap_height_pt: Option<f64>,
) -> Value {
    let w_pt = (crop[2] - crop[0]).abs() * unit;
    let h_pt = (crop[3] - crop[1]).abs() * unit;
    let dpi = compute_smart_dpi(min_cap_height_pt);
    let w_px = (w_pt * dpi as f64 / 72.0).ceil().max(1.0) as u64;
    let h_px = (h_pt * dpi as f64 / 72.0).ceil().max(1.0) as u64;
    let total_px = w_px.saturating_mul(h_px);
    if total_px <= SINGLE_PASS_MAX_PIXELS {
        return json!({
            "dpi": dpi,
            "width_px": w_px,
            "height_px": h_px,
            "pixels": total_px,
            "mode": "single_pass",
            "tile_count": 1,
            "overlap_px": 0,
        });
    }
    let step = u64::from(TILE_SIZE_PX - TILE_OVERLAP_PX);
    let cols = if w_px <= u64::from(TILE_SIZE_PX) {
        1
    } else {
        (w_px - u64::from(TILE_OVERLAP_PX)).div_ceil(step)
    };
    let rows = if h_px <= u64::from(TILE_SIZE_PX) {
        1
    } else {
        (h_px - u64::from(TILE_OVERLAP_PX)).div_ceil(step)
    };
    let raw_tiles = cols.saturating_mul(rows) as usize;
    let truncated = raw_tiles > MAX_TILES_PER_PAGE;
    json!({
        "dpi": dpi,
        "width_px": w_px,
        "height_px": h_px,
        "pixels": total_px,
        "mode": "tiled",
        "tile_size_px": TILE_SIZE_PX,
        "overlap_px": TILE_OVERLAP_PX,
        "cols": cols,
        "rows": rows,
        "tile_count": raw_tiles.min(MAX_TILES_PER_PAGE),
        "truncated": truncated,
    })
}

pub(crate) fn geometry(xref: &XRef, page: &Dict<'_>) -> Result<Option<Value>> {
    let Some(media) = inherited_rect(xref, page, b"MediaBox")? else {
        return Ok(None);
    };
    let crop = inherited_rect(xref, page, b"CropBox")?.unwrap_or_else(|| media.clone());
    let rotate = match get_inherited(xref, page, b"Rotate")? {
        Some((_, Object::Number(n))) => n.as_i64().rem_euclid(360),
        _ => 0,
    };
    let unit = match get_inherited(xref, page, b"UserUnit")? {
        Some((_, Object::Number(n))) => n.as_f64(),
        _ => 1.0,
    };
    ensure!(
        unit.is_finite() && unit > 0.0 && unit <= 75_000.0,
        Error::Ambiguous
    );
    Ok(Some(json!({
        "media": media,
        "crop": crop,
        "rotate": rotate,
        "unit": unit,
    })))
}

#[allow(dead_code)]
pub(crate) fn rect_vec_for_page(r: Rect) -> Vec<f64> {
    rect_to_vec(r)
}
