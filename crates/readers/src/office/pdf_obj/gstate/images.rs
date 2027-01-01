//! Structural placements only. Never decode the image stream in the operator pass.
use super::*;
use state::apply_ctm;

pub(super) fn form_matrix(dict: &Dict<'_>) -> Option<[f64; 6]> {
    let a = dict.get::<Array<'_>>(b"Matrix")?;
    if a.raw_iter().take(7).count() != 6 {
        return None;
    }
    let mut values = a.iter::<f64>();
    let mut matrix = [0.0; 6];
    for n in &mut matrix {
        *n = values.next().filter(|v| v.is_finite())?;
    }
    Some(matrix)
}

fn bounds(ctm: [f64; 6]) -> Option<[f64; 4]> {
    let bounded = |v: f64| v.is_finite() && v.abs() <= geometry::MAX_COORD_PT;
    if !ctm.into_iter().all(bounded) {
        return None;
    }
    let [a, b, c, d, _, _] = ctm;
    let scale = a.abs().max(b.abs()).max(c.abs()).max(d.abs());
    if (a * d - b * c).abs() <= f64::EPSILON * scale * scale {
        return None;
    }
    let mut rect = [
        f64::INFINITY,
        f64::INFINITY,
        f64::NEG_INFINITY,
        f64::NEG_INFINITY,
    ];
    for (x, y) in [(0., 0.), (1., 0.), (0., 1.), (1., 1.)] {
        let (u, v) = apply_ctm(ctm, x, y);
        if !bounded(u) || !bounded(v) {
            return None;
        }
        rect = [
            rect[0].min(u),
            rect[1].min(v),
            rect[2].max(u),
            rect[3].max(v),
        ];
    }
    (rect[0] < rect[2] && rect[1] < rect[3]).then_some(rect)
}

fn dimensions(dict: &Dict<'_>) -> Option<(i32, i32)> {
    let width = dict.get::<i32>(b"Width")?;
    let height = dict.get::<i32>(b"Height")?;
    // Apply the same decoded pixel ceiling to all image formats.
    (width > 0 && height > 0 && width as u64 * height as u64 <= dos::JBIG2_MAX_PIXELS)
        .then_some((width, height))
}

pub(super) fn record(
    scan: &mut ScanState,
    gs: &GState,
    dict: &Dict<'_>,
    id: Option<ObjId>,
    hidden: bool,
) {
    // Count invocations rather than distinct resources, even inside repeated Forms.
    scan.image_ordinal += 1;
    if scan.image_ordinal > MAX_PAGE_IMAGES {
        push_gap(&mut scan.gaps, "image_placement_limit");
        return;
    }
    if hidden || gs.fill_alpha == 0.0 {
        push_gap(&mut scan.gaps, "image_placement_hidden");
        return;
    }
    let id = id.filter(|&(n, g)| n > 0 && u16::try_from(g).is_ok());
    let (Some(object), Some((width, height)), Some(rect)) = (
        id,
        dimensions(dict),
        bounds(gs.ctm).filter(|_| gs.ctm_valid),
    ) else {
        push_gap(&mut scan.gaps, "image_placement_unresolved");
        return;
    };
    if let Some(clip) = gs.clip_rect {
        let [x0, y0, x1, y1] = state::rect_intersect(rect, clip);
        if x1 <= x0 || y1 <= y0 {
            push_gap(&mut scan.gaps, "image_placement_hidden");
            return;
        }
    }
    scan.image_placements.push(json!({
        "object": object, "width": width, "height": height,
        "ctm": gs.ctm, "ordinal": scan.image_ordinal,
    }));
}
