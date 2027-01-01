//! Graphics state types, matrix/color/clipping math, and Channel A segment accumulator.

use super::super::*;

#[derive(Clone, Debug)]
pub(crate) struct GState {
    pub(super) ctm_valid: bool,
    pub(super) ctm: [f64; 6],
    pub(super) clip_rect: Option<[f64; 4]>,
    pub(super) tr: i64,
    pub(super) fill_alpha: f64,
    pub(super) stroke_alpha: f64,
    pub(super) fill_rgb: [f64; 3],
    pub(super) stroke_rgb: [f64; 3],
    pub(super) line_width: f64,
    pub(super) dashed: bool,
    pub(super) font_size: f64,
    pub(super) text_matrix: [f64; 6],
    pub(super) hidden_oc: bool,
}

impl Default for GState {
    fn default() -> Self {
        Self {
            ctm_valid: true,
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
    pub(super) image_ordinal: usize,
    pub image_placements: Vec<Value>,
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
            image_ordinal: 0,
            image_placements: Vec::new(),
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

    pub(super) fn record_segment(&mut self, seg: HvSegment) {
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

pub(super) fn mat_mul(a: [f64; 6], b: [f64; 6]) -> [f64; 6] {
    [
        a[0] * b[0] + a[2] * b[1],
        a[1] * b[0] + a[3] * b[1],
        a[0] * b[2] + a[2] * b[3],
        a[1] * b[2] + a[3] * b[3],
        a[0] * b[4] + a[2] * b[5] + a[4],
        a[1] * b[4] + a[3] * b[5] + a[5],
    ]
}

pub(super) fn apply_ctm(m: [f64; 6], x: f64, y: f64) -> (f64, f64) {
    (m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5])
}

pub(super) fn is_near_white(rgb: [f64; 3]) -> bool {
    rgb[0] > 0.96 && rgb[1] > 0.96 && rgb[2] > 0.96
}

pub(super) fn rgb_close(a: [f64; 3], b: [f64; 3]) -> bool {
    (a[0] - b[0]).abs() < 0.01 && (a[1] - b[1]).abs() < 0.01 && (a[2] - b[2]).abs() < 0.01
}

pub(super) fn cmyk_to_rgb(c: f64, m: f64, y: f64, k: f64) -> [f64; 3] {
    [
        (1.0 - c) * (1.0 - k),
        (1.0 - m) * (1.0 - k),
        (1.0 - y) * (1.0 - k),
    ]
}

pub(super) fn rect_intersect(a: [f64; 4], b: [f64; 4]) -> [f64; 4] {
    let x0 = a[0].max(b[0]);
    let y0 = a[1].max(b[1]);
    let x1 = a[2].min(b[2]).max(x0);
    let y1 = a[3].min(b[3]).max(y0);
    [x0, y0, x1, y1]
}

pub(super) fn point_in_clip(clip: Option<[f64; 4]>, x: f64, y: f64) -> bool {
    match clip {
        None => true,
        Some([x0, y0, x1, y1]) => x >= x0 - 0.5 && x <= x1 + 0.5 && y >= y0 - 0.5 && y <= y1 + 0.5,
    }
}

pub(super) fn seg_visible_in_clip(
    clip: Option<[f64; 4]>,
    x0: f64,
    y0: f64,
    x1: f64,
    y1: f64,
) -> bool {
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

/// Extracts up to 6 numeric operands onto the stack without heap allocation.
pub(super) fn nums6(ops: &[Object<'_>]) -> ([f64; 6], usize) {
    let mut out = [0.0f64; 6];
    let mut count = 0usize;
    for o in ops {
        if let Object::Number(n) = o {
            if count < 6 {
                out[count] = n.as_f64();
            }
            count += 1;
        }
    }
    (out, count)
}

pub(super) fn read_ext_gstate(res: Option<&Dict<'_>>, name: &[u8], gs: &mut GState) {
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

pub(super) fn handle_color_and_style(
    op: &[u8],
    ops: &[Object<'_>],
    res: Option<&Dict<'_>>,
    gs: &mut GState,
) -> bool {
    let (n, len) = nums6(ops);
    match op {
        b"cm" => {
            if len == 6 && ops.len() == 6 && n.iter().all(|v| v.is_finite()) {
                gs.ctm = mat_mul(gs.ctm, n);
            } else {
                gs.ctm_valid = false;
            }
        }
        b"w" => {
            if len >= 1 && n[0].is_finite() && n[0] >= 0.0 {
                gs.line_width = n[0];
            }
        }
        b"d" => {
            if let Some(Object::Array(arr)) = ops.first() {
                gs.dashed = arr.iter::<f64>().any(|v| v > 0.0);
            }
        }
        b"gs" => {
            if let Some(Object::Name(name)) = ops.first() {
                read_ext_gstate(res, name.as_ref(), gs);
            }
        }
        b"g" if len >= 1 => {
            let c = n[0].clamp(0.0, 1.0);
            gs.fill_rgb = [c, c, c];
        }
        b"G" if len >= 1 => {
            let c = n[0].clamp(0.0, 1.0);
            gs.stroke_rgb = [c, c, c];
        }
        b"rg" if len >= 3 => {
            gs.fill_rgb = [
                n[0].clamp(0.0, 1.0),
                n[1].clamp(0.0, 1.0),
                n[2].clamp(0.0, 1.0),
            ];
        }
        b"RG" if len >= 3 => {
            gs.stroke_rgb = [
                n[0].clamp(0.0, 1.0),
                n[1].clamp(0.0, 1.0),
                n[2].clamp(0.0, 1.0),
            ];
        }
        b"k" if len >= 4 => gs.fill_rgb = cmyk_to_rgb(n[0], n[1], n[2], n[3]),
        b"K" if len >= 4 => gs.stroke_rgb = cmyk_to_rgb(n[0], n[1], n[2], n[3]),
        _ => return false,
    }
    true
}
