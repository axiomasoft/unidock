//! Path construction, stroke/fill Channel A emission, and corner drawing frame detector.

use super::super::*;
use super::state::{
    GState, HvSegment, ScanState, apply_ctm, is_near_white, nums6, rect_intersect, rgb_close,
    seg_visible_in_clip,
};

#[derive(Default)]
pub(super) struct PathBuilder {
    cur_pt: Option<(f64, f64)>,
    start_pt: Option<(f64, f64)>,
    lines: Vec<((f64, f64), (f64, f64))>,
    rects: Vec<[f64; 4]>,
    bbox: Option<[f64; 4]>,
}

impl PathBuilder {
    fn extend_bbox(&mut self, x: f64, y: f64) {
        self.bbox = Some(match self.bbox {
            None => [x, y, x, y],
            Some([x0, y0, x1, y1]) => [x0.min(x), y0.min(y), x1.max(x), y1.max(y)],
        });
    }

    fn reset(&mut self) {
        self.lines.clear();
        self.rects.clear();
        self.cur_pt = None;
        self.start_pt = None;
        self.bbox = None;
    }

    pub(super) fn handle_op(
        &mut self,
        op: &[u8],
        ops: &[Object<'_>],
        gs: &mut GState,
        state: &mut ScanState,
    ) -> bool {
        match op {
            b"m" => {
                let (n, len) = nums6(ops);
                if len >= 2 {
                    let p = apply_ctm(gs.ctm, n[0], n[1]);
                    self.cur_pt = Some(p);
                    self.start_pt = Some(p);
                    self.extend_bbox(p.0, p.1);
                }
                count_vec(state, gs.hidden_oc);
            }
            b"l" => {
                let (n, len) = nums6(ops);
                if len >= 2 {
                    let p = apply_ctm(gs.ctm, n[0], n[1]);
                    if let Some(prev) = self.cur_pt {
                        self.lines.push((prev, p));
                    }
                    self.cur_pt = Some(p);
                    self.extend_bbox(p.0, p.1);
                }
                count_vec(state, gs.hidden_oc);
            }
            b"h" => {
                if let (Some(prev), Some(st)) = (self.cur_pt, self.start_pt) {
                    self.lines.push((prev, st));
                    self.cur_pt = Some(st);
                }
                count_vec(state, gs.hidden_oc);
            }
            b"re" => {
                let (n, len) = nums6(ops);
                if len >= 4 {
                    let p0 = apply_ctm(gs.ctm, n[0], n[1]);
                    let p1 = apply_ctm(gs.ctm, n[0] + n[2], n[1] + n[3]);
                    let rect = [
                        p0.0.min(p1.0),
                        p0.1.min(p1.1),
                        p0.0.max(p1.0),
                        p0.1.max(p1.1),
                    ];
                    self.rects.push(rect);
                    self.extend_bbox(rect[0], rect[1]);
                    self.extend_bbox(rect[2], rect[3]);
                }
                count_vec(state, gs.hidden_oc);
            }
            b"c" | b"v" | b"y" => count_vec(state, gs.hidden_oc),
            b"W" | b"W*" => {
                state.clip_ops += 1;
                if let Some(bb) = self.bbox {
                    gs.clip_rect = Some(match gs.clip_rect {
                        None => bb,
                        Some(existing) => rect_intersect(existing, bb),
                    });
                }
            }
            b"S" | b"s" => {
                count_vec(state, gs.hidden_oc);
                state.z_index = state.z_index.saturating_add(1);
                if op == b"s"
                    && let (Some(prev), Some(st)) = (self.cur_pt, self.start_pt)
                {
                    self.lines.push((prev, st));
                }
                for (a, b) in self.lines.drain(..) {
                    emit_stroke_segment(state, gs, a, b);
                }
                for r in self.rects.drain(..) {
                    emit_rect_stroke(state, gs, r);
                }
                self.reset();
            }
            b"f" | b"f*" | b"F" => {
                count_vec(state, gs.hidden_oc);
                state.z_index = state.z_index.saturating_add(1);
                for r in self.rects.drain(..) {
                    emit_thin_fill_rect(state, gs, r);
                }
                self.reset();
            }
            b"B" | b"B*" | b"b" | b"b*" => {
                count_vec(state, gs.hidden_oc);
                state.z_index = state.z_index.saturating_add(1);
                if matches!(op, b"b" | b"b*")
                    && let (Some(prev), Some(st)) = (self.cur_pt, self.start_pt)
                {
                    self.lines.push((prev, st));
                }
                let skip_fill = rgb_close(gs.fill_rgb, gs.stroke_rgb);
                for (a, b) in self.lines.drain(..) {
                    emit_stroke_segment(state, gs, a, b);
                }
                for r in self.rects.drain(..) {
                    emit_rect_stroke(state, gs, r);
                    if !skip_fill {
                        emit_thin_fill_rect(state, gs, r);
                    }
                }
                self.reset();
            }
            b"n" => self.reset(),
            _ => return false,
        }
        true
    }
}

fn count_vec(state: &mut ScanState, hidden: bool) {
    if hidden {
        state.hidden_oc_ops += 1;
    } else {
        state.vector_ops += 1;
    }
}

fn emit_rect_stroke(state: &mut ScanState, gs: &GState, [x0, y0, x1, y1]: [f64; 4]) {
    emit_stroke_segment(state, gs, (x0, y0), (x1, y0));
    emit_stroke_segment(state, gs, (x1, y0), (x1, y1));
    emit_stroke_segment(state, gs, (x1, y1), (x0, y1));
    emit_stroke_segment(state, gs, (x0, y1), (x0, y0));
}

fn emit_stroke_segment(state: &mut ScanState, gs: &GState, p0: (f64, f64), p1: (f64, f64)) {
    if gs.hidden_oc || gs.stroke_alpha <= 0.1 || is_near_white(gs.stroke_rgb) {
        return;
    }
    if !seg_visible_in_clip(gs.clip_rect, p0.0, p0.1, p1.0, p1.1) {
        return;
    }
    let dx = (p1.0 - p0.0).abs();
    let dy = (p1.1 - p0.1).abs();
    let orientation = if dy <= 0.5 && dx >= 4.0 {
        "H"
    } else if dx <= 0.5 && dy >= 4.0 {
        "V"
    } else {
        return;
    };
    let (x0, y0, x1, y1) = if orientation == "H" {
        let y = (p0.1 + p1.1) * 0.5;
        (p0.0.min(p1.0), y, p0.0.max(p1.0), y)
    } else {
        let x = (p0.0 + p1.0) * 0.5;
        (x, p0.1.min(p1.1), x, p0.1.max(p1.1))
    };
    let scale = (gs.ctm[0].hypot(gs.ctm[1]) + gs.ctm[2].hypot(gs.ctm[3])) * 0.5;
    let thickness_pt = (gs.line_width * scale.max(0.1)).max(0.1);
    if let (Ok(x0m), Ok(y0m), Ok(x1m), Ok(y1m), Ok(tm)) = (
        geometry::f64_to_pdf_mpt(x0),
        geometry::f64_to_pdf_mpt(y0),
        geometry::f64_to_pdf_mpt(x1),
        geometry::f64_to_pdf_mpt(y1),
        geometry::f64_to_pdf_mpt(thickness_pt),
    ) {
        state.record_segment(HvSegment {
            orientation,
            x0_mpt: x0m,
            y0_mpt: y0m,
            x1_mpt: x1m,
            y1_mpt: y1m,
            thickness_mpt: tm,
            kind: "stroke",
            dashed: gs.dashed,
            z_index: state.z_index,
        });
    }
}

fn emit_thin_fill_rect(state: &mut ScanState, gs: &GState, rect: [f64; 4]) {
    if gs.hidden_oc || gs.fill_alpha <= 0.1 || is_near_white(gs.fill_rgb) {
        return;
    }
    let [x0, y0, x1, y1] = rect;
    if !seg_visible_in_clip(gs.clip_rect, x0, y0, x1, y1) {
        return;
    }
    let w = (x1 - x0).abs();
    let h = (y1 - y0).abs();
    let min_dim = w.min(h);
    let max_dim = w.max(h);
    if min_dim > 3.5 || max_dim < 4.0 || max_dim / min_dim.max(1e-6) < 4.0 {
        return;
    }
    let (orientation, sx0, sy0, sx1, sy1) = if w >= h {
        let cy = (y0 + y1) * 0.5;
        ("H", x0.min(x1), cy, x0.max(x1), cy)
    } else {
        let cx = (x0 + x1) * 0.5;
        ("V", cx, y0.min(y1), cx, y0.max(y1))
    };
    if let (Ok(x0m), Ok(y0m), Ok(x1m), Ok(y1m), Ok(tm)) = (
        geometry::f64_to_pdf_mpt(sx0),
        geometry::f64_to_pdf_mpt(sy0),
        geometry::f64_to_pdf_mpt(sx1),
        geometry::f64_to_pdf_mpt(sy1),
        geometry::f64_to_pdf_mpt(min_dim),
    ) {
        state.record_segment(HvSegment {
            orientation,
            x0_mpt: x0m,
            y0_mpt: y0m,
            x1_mpt: x1m,
            y1_mpt: y1m,
            thickness_mpt: tm,
            kind: "thin_fill",
            dashed: false,
            z_index: state.z_index,
        });
    }
}

/// Domain-neutral bottom-right corner frame localization from Channel A segments.
pub(crate) fn detect_drawing_frame(segments: &[HvSegment], crop: &[f64]) -> Option<Value> {
    if crop.len() != 4 || segments.len() < 4 {
        return None;
    }
    let w = (crop[2] - crop[0]).abs();
    let h = (crop[3] - crop[1]).abs();
    if w <= 1.0 || h <= 1.0 {
        return None;
    }
    let min_x = geometry::f64_to_pdf_mpt(crop[0] + 0.5 * w).ok()?;
    let max_y = geometry::f64_to_pdf_mpt(crop[1] + 0.35 * h).ok()?;
    let mut h_lines = 0usize;
    let mut v_lines = 0usize;
    let mut bx0 = i64::MAX;
    let mut by0 = i64::MAX;
    let mut bx1 = i64::MIN;
    let mut by1 = i64::MIN;
    for seg in segments {
        if seg.x1_mpt >= min_x && seg.y0_mpt <= max_y {
            if seg.orientation == "H" {
                h_lines += 1;
            } else {
                v_lines += 1;
            }
            bx0 = bx0.min(seg.x0_mpt.min(seg.x1_mpt));
            by0 = by0.min(seg.y0_mpt.min(seg.y1_mpt));
            bx1 = bx1.max(seg.x0_mpt.max(seg.x1_mpt));
            by1 = by1.max(seg.y0_mpt.max(seg.y1_mpt));
        }
    }
    if h_lines >= 2 && v_lines >= 2 && bx1 > bx0 && by1 > by0 {
        Some(json!({
            "bbox_mpt": [bx0, by0, bx1, by1],
            "h_lines": h_lines,
            "v_lines": v_lines,
        }))
    } else {
        None
    }
}
