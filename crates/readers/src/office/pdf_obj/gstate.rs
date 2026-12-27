//! Bounded GState interpreter and Channel A visible H/V segment extractor.
use super::*;
use std::collections::BTreeSet;

#[derive(Clone, Debug)]
struct GState {
    ctm: [f64; 6],
    clip_rect: Option<[f64; 4]>,
    tr: i64,
    fill_alpha: f64,
    stroke_alpha: f64,
    fill_rgb: [f64; 3],
    stroke_rgb: [f64; 3],
    line_width: f64,
    dashed: bool,
    font_size: f64,
    text_matrix: [f64; 6],
    hidden_oc: bool,
}

impl Default for GState {
    fn default() -> Self {
        Self {
            ctm: [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
            clip_rect: None,
            tr: 0,
            fill_alpha: 1.0,
            stroke_alpha: 1.0,
            fill_rgb: [0.0, 0.0, 0.0],
            stroke_rgb: [0.0, 0.0, 0.0],
            line_width: 1.0,
            dashed: false,
            font_size: 12.0,
            text_matrix: [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
            hidden_oc: false,
        }
    }
}

#[derive(Clone, Debug)]
pub(crate) struct HvSegment {
    pub orientation: &'static str,
    pub x0_mpt: i64,
    pub y0_mpt: i64,
    pub x1_mpt: i64,
    pub y1_mpt: i64,
    pub thickness_mpt: i64,
    pub kind: &'static str,
    pub dashed: bool,
    pub z_index: u32,
}

impl HvSegment {
    pub(crate) fn to_json(&self) -> Value {
        json!({
            "o": self.orientation,
            "x0": self.x0_mpt,
            "y0": self.y0_mpt,
            "x1": self.x1_mpt,
            "y1": self.y1_mpt,
            "t": self.thickness_mpt,
            "k": self.kind,
            "d": self.dashed,
            "z": self.z_index,
        })
    }
}

pub(crate) struct ScanState {
    pub total_ops: usize,
    pub ops_limit: usize,
    pub text_ops: usize,
    pub invisible_text_ops: usize,
    pub clip_text_ops: usize,
    pub low_contrast_text_ops: usize,
    pub clipped_text_ops: usize,
    pub image_ops: usize,
    pub form_ops: usize,
    pub vector_ops: usize,
    pub clip_ops: usize,
    pub hidden_oc_ops: usize,
    pub hidden_oc_text_ops: usize,
    pub xobj_invocations: usize,
    pub z_index: u32,
    pub min_cap_height_pt: Option<f64>,
    pub raw_hv_count: usize,
    pub channel_a_overflow: bool,
    pub segments: Vec<HvSegment>,
    pub gaps: Vec<String>,
    pub shx_comment_count: usize,
    pub inflate_budget: dos::DocInflateBudget,
}

impl ScanState {
    pub(crate) fn new(page_budget: usize, shx_comment_count: usize) -> Self {
        Self {
            total_ops: 0,
            ops_limit: dos::OPS_MAX_PAGE,
            text_ops: 0,
            invisible_text_ops: 0,
            clip_text_ops: 0,
            low_contrast_text_ops: 0,
            clipped_text_ops: 0,
            image_ops: 0,
            form_ops: 0,
            vector_ops: 0,
            clip_ops: 0,
            hidden_oc_ops: 0,
            hidden_oc_text_ops: 0,
            xobj_invocations: 0,
            z_index: 0,
            min_cap_height_pt: None,
            raw_hv_count: 0,
            channel_a_overflow: false,
            segments: Vec::new(),
            gaps: Vec::new(),
            shx_comment_count,
            inflate_budget: dos::DocInflateBudget::new(page_budget),
        }
    }

    pub(crate) fn tr3_class(&self) -> Option<&'static str> {
        if self.invisible_text_ops == 0 {
            return None;
        }
        if self.image_ops > 0 {
            Some("ocr_embedded_layer")
        } else if self.shx_comment_count > 0 || (self.vector_ops >= 100 && self.image_ops == 0) {
            Some("autocad_shx_hidden_text")
        } else {
            Some("hidden_text_injection")
        }
    }

    fn record_segment(&mut self, seg: HvSegment) {
        if self.channel_a_overflow {
            return;
        }
        self.raw_hv_count += 1;
        if self.raw_hv_count > dos::CHANNEL_A_MAX_SEGMENTS {
            self.channel_a_overflow = true;
            self.segments.clear();
            push_gap(&mut self.gaps, "vector_segment_overflow");
            return;
        }
        self.segments.push(seg);
    }
}

fn mat_mul(a: [f64; 6], b: [f64; 6]) -> [f64; 6] {
    [
        a[0] * b[0] + a[2] * b[1],
        a[1] * b[0] + a[3] * b[1],
        a[0] * b[2] + a[2] * b[3],
        a[1] * b[2] + a[3] * b[3],
        a[0] * b[4] + a[2] * b[5] + a[4],
        a[1] * b[4] + a[3] * b[5] + a[5],
    ]
}

fn apply_ctm(m: [f64; 6], x: f64, y: f64) -> (f64, f64) {
    (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])
}

fn is_near_white(rgb: [f64; 3]) -> bool {
    rgb[0] > 0.96 && rgb[1] > 0.96 && rgb[2] > 0.96
}

fn rgb_close(a: [f64; 3], b: [f64; 3]) -> bool {
    (a[0] - b[0]).abs() < 0.01 && (a[1] - b[1]).abs() < 0.01 && (a[2] - b[2]).abs() < 0.01
}

fn cmyk_to_rgb(c: f64, m: f64, y: f64, k: f64) -> [f64; 3] {
    [
        (1.0 - c) * (1.0 - k),
        (1.0 - m) * (1.0 - k),
        (1.0 - y) * (1.0 - k),
    ]
}

fn rect_intersect(a: [f64; 4], b: [f64; 4]) -> [f64; 4] {
    let x0 = a[0].max(b[0]);
    let y0 = a[1].max(b[1]);
    let x1 = a[2].min(b[2]).max(x0);
    let y1 = a[3].min(b[3]).max(y0);
    [x0, y0, x1, y1]
}

fn point_in_clip(clip: Option<[f64; 4]>, x: f64, y: f64) -> bool {
    match clip {
        None => true,
        Some([x0, y0, x1, y1]) => x >= x0 - 0.5 && x <= x1 + 0.5 && y >= y0 - 0.5 && y <= y1 + 0.5,
    }
}

fn seg_visible_in_clip(clip: Option<[f64; 4]>, x0: f64, y0: f64, x1: f64, y1: f64) -> bool {
    match clip {
        None => true,
        Some([cx0, cy0, cx1, cy1]) => {
            if cx1 <= cx0 || cy1 <= cy0 {
                return false;
            }
            let minx = x0.min(x1);
            let maxx = x0.max(x1);
            let miny = y0.min(y1);
            let maxy = y0.max(y1);
            !(maxx < cx0 || minx > cx1 || maxy < cy0 || miny > cy1)
        }
    }
}

fn nums(ops: &[Object<'_>]) -> Vec<f64> {
    ops.iter()
        .filter_map(|o| match o {
            Object::Number(n) => Some(n.as_f64()),
            _ => None,
        })
        .collect()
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

fn read_ext_gstate(res: Option<&Dict<'_>>, name: &[u8], gs: &mut GState) {
    let Some(ext_dict) = res.and_then(|r| get_dict(r, b"ExtGState")) else {
        return;
    };
    let Some(entry) = get_dict(&ext_dict, name) else {
        return;
    };
    if let Some(ca) = entry.get::<f64>(b"ca") {
        gs.fill_alpha = ca.clamp(0.0, 1.0);
    }
    if let Some(ca_s) = entry.get::<f64>(b"CA") {
        gs.stroke_alpha = ca_s.clamp(0.0, 1.0);
    }
    if let Some(lw) = entry.get::<f64>(b"LW")
        && lw.is_finite()
        && lw >= 0.0
    {
        gs.line_width = lw;
    }
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn scan_ops(
    xref: &XRef,
    res: Option<&Dict<'_>>,
    bytes: &[u8],
    depth: usize,
    oc: &OcConfig,
    parent_hidden: bool,
    parent_ctm: [f64; 6],
    active_forms: &mut BTreeSet<ObjId>,
    state: &mut ScanState,
) -> Result<()> {
    ensure!(depth <= dos::XOBJ_MAX_DEPTH, Error::Limit);
    let mut gs = GState {
        ctm: parent_ctm,
        hidden_oc: parent_hidden,
        ..GState::default()
    };
    let mut stack: Vec<GState> = Vec::new();
    // Local OC stack guarantees unclosed BDC never leaks out of a Form XObject.
    let mut oc_stack: Vec<bool> = Vec::new();
    let mut hidden_depth: usize = usize::from(parent_hidden);
    let mut cur_pt: Option<(f64, f64)> = None;
    let mut start_pt: Option<(f64, f64)> = None;
    let mut path_lines: Vec<((f64, f64), (f64, f64))> = Vec::new();
    let mut path_rects: Vec<[f64; 4]> = Vec::new();
    let mut path_bbox: Option<[f64; 4]> = None;

    let extend_bbox = |bb: &mut Option<[f64; 4]>, x: f64, y: f64| {
        *bb = Some(match *bb {
            None => [x, y, x, y],
            Some([x0, y0, x1, y1]) => [x0.min(x), y0.min(y), x1.max(x), y1.max(y)],
        });
    };

    let mut iter = UntypedIter::new(bytes);
    while let Some(instr) = iter.next() {
        state.total_ops += 1;
        ensure!(state.total_ops <= state.ops_limit, Error::Limit);
        let op: &[u8] = instr.operator;
        let ops: Vec<Object<'_>> = instr.operands().cloned().collect();
        match op {
            b"q" => {
                ensure!(stack.len() < dos::GSTATE_MAX_DEPTH, Error::Limit);
                stack.push(gs.clone());
            }
            b"Q" => {
                if let Some(prev) = stack.pop() {
                    gs = prev;
                    gs.hidden_oc = hidden_depth > 0;
                } else {
                    push_gap(&mut state.gaps, "unbalanced_q_q");
                }
            }
            b"cm" => {
                let n = nums(&ops);
                if n.len() >= 6 && n[..6].iter().all(|v| v.is_finite()) {
                    let m = [n[0], n[1], n[2], n[3], n[4], n[5]];
                    gs.ctm = mat_mul(gs.ctm, m);
                }
            }
            b"w" => {
                if let Some(&lw) = nums(&ops).first()
                    && lw.is_finite()
                    && lw >= 0.0
                {
                    gs.line_width = lw;
                }
            }
            b"d" => {
                if let Some(Object::Array(arr)) = ops.first() {
                    let dash_vals: Vec<f64> = arr.iter::<f64>().collect();
                    gs.dashed = !dash_vals.is_empty() && dash_vals.iter().any(|&v| v > 0.0);
                }
            }
            b"gs" => {
                if let Some(Object::Name(name)) = ops.first() {
                    read_ext_gstate(res, name.as_ref(), &mut gs);
                }
            }
            b"g" => {
                if let Some(&v) = nums(&ops).first() {
                    let c = v.clamp(0.0, 1.0);
                    gs.fill_rgb = [c, c, c];
                }
            }
            b"G" => {
                if let Some(&v) = nums(&ops).first() {
                    let c = v.clamp(0.0, 1.0);
                    gs.stroke_rgb = [c, c, c];
                }
            }
            b"rg" => {
                let n = nums(&ops);
                if n.len() >= 3 {
                    gs.fill_rgb = [
                        n[0].clamp(0.0, 1.0),
                        n[1].clamp(0.0, 1.0),
                        n[2].clamp(0.0, 1.0),
                    ];
                }
            }
            b"RG" => {
                let n = nums(&ops);
                if n.len() >= 3 {
                    gs.stroke_rgb = [
                        n[0].clamp(0.0, 1.0),
                        n[1].clamp(0.0, 1.0),
                        n[2].clamp(0.0, 1.0),
                    ];
                }
            }
            b"k" => {
                let n = nums(&ops);
                if n.len() >= 4 {
                    gs.fill_rgb = cmyk_to_rgb(n[0], n[1], n[2], n[3]);
                }
            }
            b"K" => {
                let n = nums(&ops);
                if n.len() >= 4 {
                    gs.stroke_rgb = cmyk_to_rgb(n[0], n[1], n[2], n[3]);
                }
            }
            b"BMC" => {
                ensure!(oc_stack.len() < dos::OC_MAX_DEPTH, Error::Limit);
                oc_stack.push(false);
            }
            b"BDC" => {
                ensure!(oc_stack.len() < dos::OC_MAX_DEPTH, Error::Limit);
                let mut entered_hidden = false;
                if matches!(ops.first(), Some(Object::Name(n)) if n.as_ref() == b"OC")
                    && let Some(prop) = ops.get(1)
                {
                    let hidden = match prop {
                        Object::Name(name) => {
                            let props_dict = res.and_then(|r| get_dict(r, b"Properties"));
                            if let Some(pd) = props_dict {
                                if let Some(raw_oc) = pd.get_raw::<Object<'_>>(name.as_ref()) {
                                    oc::is_oc_hidden_obj(xref, raw_oc, oc, &mut state.gaps)?
                                } else {
                                    push_gap(&mut state.gaps, "oc_property_unresolved");
                                    false
                                }
                            } else {
                                push_gap(&mut state.gaps, "oc_property_unresolved");
                                false
                            }
                        }
                        Object::Dict(d) => oc::is_oc_hidden_obj(
                            xref,
                            MaybeRef::NotRef(Object::Dict(d.clone())),
                            oc,
                            &mut state.gaps,
                        )?,
                        _ => false,
                    };
                    if hidden {
                        entered_hidden = true;
                        hidden_depth += 1;
                        gs.hidden_oc = true;
                    }
                }
                oc_stack.push(entered_hidden);
            }
            b"EMC" => {
                if oc_stack.pop() == Some(true) {
                    hidden_depth = hidden_depth.saturating_sub(1);
                    gs.hidden_oc = hidden_depth > 0;
                }
            }
            b"BT" => gs.text_matrix = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
            b"Tm" => {
                let n = nums(&ops);
                if n.len() >= 6 && n[..6].iter().all(|v| v.is_finite()) {
                    gs.text_matrix = [n[0], n[1], n[2], n[3], n[4], n[5]];
                }
            }
            b"Td" | b"TD" => {
                let n = nums(&ops);
                if n.len() >= 2 && n[0].is_finite() && n[1].is_finite() {
                    gs.text_matrix = mat_mul(gs.text_matrix, [1.0, 0.0, 0.0, 1.0, n[0], n[1]]);
                }
            }
            b"Tf" => {
                if let Some(&sz) = nums(&ops).first()
                    && sz.is_finite()
                    && sz > 0.1
                {
                    gs.font_size = sz;
                    let eff = sz * gs.ctm[0].hypot(gs.ctm[1]).max(0.1);
                    if eff > 0.5 && eff < 120.0 {
                        state.min_cap_height_pt = Some(
                            state
                                .min_cap_height_pt
                                .map_or(eff * 0.7, |cur| cur.min(eff * 0.7)),
                        );
                    }
                }
            }
            b"Tr" => {
                if let Some(Object::Number(n)) = ops.first() {
                    gs.tr = n.as_i64();
                }
            }
            b"Tj" | b"TJ" | b"'" | b"\"" => {
                state.z_index = state.z_index.saturating_add(1);
                if gs.hidden_oc {
                    state.hidden_oc_ops += 1;
                    state.hidden_oc_text_ops += 1;
                } else {
                    state.text_ops += 1;
                    if gs.tr == 3 {
                        state.invisible_text_ops += 1;
                    } else if gs.tr == 7 {
                        state.clip_text_ops += 1;
                    }
                    if gs.fill_alpha <= 0.15 || is_near_white(gs.fill_rgb) {
                        state.low_contrast_text_ops += 1;
                    }
                    let (tx, ty) = apply_ctm(gs.ctm, gs.text_matrix[4], gs.text_matrix[5]);
                    if !point_in_clip(gs.clip_rect, tx, ty) {
                        state.clipped_text_ops += 1;
                    }
                }
            }
            b"m" => {
                let n = nums(&ops);
                if n.len() >= 2 {
                    let p = apply_ctm(gs.ctm, n[0], n[1]);
                    cur_pt = Some(p);
                    start_pt = Some(p);
                    extend_bbox(&mut path_bbox, p.0, p.1);
                }
                count_vec(state, gs.hidden_oc);
            }
            b"l" => {
                let n = nums(&ops);
                if n.len() >= 2 {
                    let p = apply_ctm(gs.ctm, n[0], n[1]);
                    if let Some(prev) = cur_pt {
                        path_lines.push((prev, p));
                    }
                    cur_pt = Some(p);
                    extend_bbox(&mut path_bbox, p.0, p.1);
                }
                count_vec(state, gs.hidden_oc);
            }
            b"h" => {
                if let (Some(prev), Some(st)) = (cur_pt, start_pt) {
                    path_lines.push((prev, st));
                    cur_pt = Some(st);
                }
                count_vec(state, gs.hidden_oc);
            }
            b"re" => {
                let n = nums(&ops);
                if n.len() >= 4 {
                    let p0 = apply_ctm(gs.ctm, n[0], n[1]);
                    let p1 = apply_ctm(gs.ctm, n[0] + n[2], n[1] + n[3]);
                    let rect = [
                        p0.0.min(p1.0),
                        p0.1.min(p1.1),
                        p0.0.max(p1.0),
                        p0.1.max(p1.1),
                    ];
                    path_rects.push(rect);
                    extend_bbox(&mut path_bbox, rect[0], rect[1]);
                    extend_bbox(&mut path_bbox, rect[2], rect[3]);
                }
                count_vec(state, gs.hidden_oc);
            }
            b"c" | b"v" | b"y" => count_vec(state, gs.hidden_oc),
            b"W" | b"W*" => {
                state.clip_ops += 1;
                if let Some(bb) = path_bbox {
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
                    && let (Some(prev), Some(st)) = (cur_pt, start_pt)
                {
                    path_lines.push((prev, st));
                }
                for (a, b) in path_lines.drain(..) {
                    emit_stroke_segment(state, &gs, a, b);
                }
                for r in path_rects.drain(..) {
                    let [x0, y0, x1, y1] = r;
                    emit_stroke_segment(state, &gs, (x0, y0), (x1, y0));
                    emit_stroke_segment(state, &gs, (x1, y0), (x1, y1));
                    emit_stroke_segment(state, &gs, (x1, y1), (x0, y1));
                    emit_stroke_segment(state, &gs, (x0, y1), (x0, y0));
                }
                cur_pt = None;
                start_pt = None;
                path_bbox = None;
            }
            b"f" | b"f*" | b"F" => {
                count_vec(state, gs.hidden_oc);
                state.z_index = state.z_index.saturating_add(1);
                for r in path_rects.drain(..) {
                    emit_thin_fill_rect(state, &gs, r);
                }
                path_lines.clear();
                cur_pt = None;
                start_pt = None;
                path_bbox = None;
            }
            b"B" | b"B*" | b"b" | b"b*" => {
                count_vec(state, gs.hidden_oc);
                state.z_index = state.z_index.saturating_add(1);
                if matches!(op, b"b" | b"b*")
                    && let (Some(prev), Some(st)) = (cur_pt, start_pt)
                {
                    path_lines.push((prev, st));
                }
                let skip_fill = rgb_close(gs.fill_rgb, gs.stroke_rgb);
                for (a, b) in path_lines.drain(..) {
                    emit_stroke_segment(state, &gs, a, b);
                }
                for r in path_rects.drain(..) {
                    let [x0, y0, x1, y1] = r;
                    emit_stroke_segment(state, &gs, (x0, y0), (x1, y0));
                    emit_stroke_segment(state, &gs, (x1, y0), (x1, y1));
                    emit_stroke_segment(state, &gs, (x1, y1), (x0, y1));
                    emit_stroke_segment(state, &gs, (x0, y1), (x0, y0));
                    if !skip_fill {
                        emit_thin_fill_rect(state, &gs, r);
                    }
                }
                cur_pt = None;
                start_pt = None;
                path_bbox = None;
            }
            b"n" => {
                path_lines.clear();
                path_rects.clear();
                cur_pt = None;
                start_pt = None;
                path_bbox = None;
            }
            b"Do" => {
                handle_do(xref, res, &ops, depth, oc, &gs, active_forms, state)?;
            }
            _ => {}
        }
    }
    Ok(())
}

fn count_vec(state: &mut ScanState, hidden: bool) {
    if hidden {
        state.hidden_oc_ops += 1;
    } else {
        state.vector_ops += 1;
    }
}

#[allow(clippy::too_many_arguments)]
fn handle_do(
    xref: &XRef,
    res: Option<&Dict<'_>>,
    ops: &[Object<'_>],
    depth: usize,
    oc: &OcConfig,
    gs: &GState,
    active_forms: &mut BTreeSet<ObjId>,
    state: &mut ScanState,
) -> Result<()> {
    let Some(Object::Name(name)) = ops.first() else {
        return Ok(());
    };
    let Some(xobjs) = res.and_then(|r| get_dict(r, b"XObject")) else {
        return Ok(());
    };
    let Some((opt_id, Object::Stream(stream))) = resolve_entry(xref, &xobjs, name.as_ref()) else {
        return Ok(());
    };
    let m = stream.dict();
    let oc_hidden = oc::is_oc_hidden_dict(xref, m, b"OC", oc, &mut state.gaps)?;
    let xobj_hidden = gs.hidden_oc || oc_hidden;
    match m.get::<Name<'_>>(b"Subtype").as_deref() {
        Some(b"Form") => {
            state.xobj_invocations += 1;
            ensure!(
                state.xobj_invocations <= dos::XOBJ_MAX_TOTAL_INVOCATIONS,
                Error::Limit
            );
            if let Some(fid) = opt_id {
                ensure!(active_forms.insert(fid), Error::Limit);
            }
            if xobj_hidden {
                state.hidden_oc_ops += 1;
            } else {
                state.form_ops += 1;
            }
            let form_matrix = m
                .get::<Array<'_>>(b"Matrix")
                .map(|a| {
                    let v: Vec<f64> = a.iter::<f64>().collect();
                    if v.len() >= 6 && v[..6].iter().all(|x| x.is_finite()) {
                        [v[0], v[1], v[2], v[3], v[4], v[5]]
                    } else {
                        [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
                    }
                })
                .unwrap_or([1.0, 0.0, 0.0, 1.0, 0.0, 0.0]);
            let next_ctm = mat_mul(gs.ctm, form_matrix);
            let nested_res = get_dict(m, b"Resources").or_else(|| res.cloned());
            let data = dos::decode_stream_bounded(&stream, &mut state.inflate_budget, false)?;
            let res_scan = scan_ops(
                xref,
                nested_res.as_ref(),
                &data,
                depth + 1,
                oc,
                xobj_hidden,
                next_ctm,
                active_forms,
                state,
            );
            if let Some(fid) = opt_id {
                active_forms.remove(&fid);
            }
            res_scan?;
        }
        Some(b"Image") => {
            if xobj_hidden {
                state.hidden_oc_ops += 1;
            } else {
                state.image_ops += 1;
            }
        }
        _ => {}
    }
    Ok(())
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
