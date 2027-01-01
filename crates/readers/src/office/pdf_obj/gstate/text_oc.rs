//! Optional Content (BDC/BMC/EMC) and text operator handlers for bounded GState scanning.

use super::super::*;
use super::state::{GState, ScanState, apply_ctm, is_near_white, mat_mul, nums6, point_in_clip};

/// Treat unresolved optional content as hidden for this scope only.
pub(super) fn hidden_layer<'a>(
    xref: &'a XRef,
    raw: Option<MaybeRef<Object<'a>>>,
    cfg: &OcConfig,
    gaps: &mut Vec<String>,
) -> Result<bool> {
    let Some(raw) = raw.filter(|v| matches!(resolve_maybe(xref, v), Some((_, Object::Dict(_)))))
    else {
        push_gap(gaps, "oc_property_unresolved");
        return Ok(true);
    };
    let mut errors = Vec::new();
    let hidden = oc::is_oc_hidden_obj(xref, raw, cfg, &mut errors)?;
    for marker in &errors {
        push_gap(gaps, marker);
    }
    Ok(hidden || !errors.is_empty())
}

#[allow(clippy::too_many_arguments)]
pub(super) fn handle_oc_op(
    op: &[u8],
    ops: &[Object<'_>],
    xref: &XRef,
    res: Option<&Dict<'_>>,
    oc_cfg: &OcConfig,
    oc_stack: &mut Vec<bool>,
    hidden_depth: &mut usize,
    gs: &mut GState,
    state: &mut ScanState,
) -> Result<bool> {
    match op {
        b"BMC" => {
            ensure!(oc_stack.len() < dos::OC_MAX_DEPTH, Error::Limit);
            oc_stack.push(false);
            Ok(true)
        }
        b"BDC" => {
            ensure!(oc_stack.len() < dos::OC_MAX_DEPTH, Error::Limit);
            let mut entered_hidden = false;
            if matches!(ops.first(), Some(Object::Name(n)) if n.as_ref() == b"OC") {
                let raw = match ops.get(1) {
                    Some(Object::Name(name)) => res
                        .and_then(|r| get_dict(r, b"Properties"))
                        .and_then(|d| d.get_raw::<Object<'_>>(name.as_ref())),
                    Some(Object::Dict(d)) => Some(MaybeRef::NotRef(Object::Dict(d.clone()))),
                    _ => None,
                };
                let hidden = hidden_layer(xref, raw, oc_cfg, &mut state.gaps)?;
                if hidden {
                    entered_hidden = true;
                    *hidden_depth += 1;
                    gs.hidden_oc = true;
                }
            }
            oc_stack.push(entered_hidden);
            Ok(true)
        }
        b"EMC" => {
            if oc_stack.pop() == Some(true) {
                *hidden_depth = hidden_depth.saturating_sub(1);
                gs.hidden_oc = *hidden_depth > 0;
            }
            Ok(true)
        }
        _ => Ok(false),
    }
}

pub(super) fn handle_text_op(
    op: &[u8],
    ops: &[Object<'_>],
    gs: &mut GState,
    state: &mut ScanState,
) -> bool {
    match op {
        b"BT" => gs.text_matrix = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        b"Tm" => {
            let (n, len) = nums6(ops);
            if len >= 6 && n.iter().all(|v| v.is_finite()) {
                gs.text_matrix = n;
            }
        }
        b"Td" | b"TD" => {
            let (n, len) = nums6(ops);
            if len >= 2 && n[0].is_finite() && n[1].is_finite() {
                gs.text_matrix = mat_mul(gs.text_matrix, [1.0, 0.0, 0.0, 1.0, n[0], n[1]]);
            }
        }
        b"Tf" => {
            let (n, len) = nums6(ops);
            if len >= 1 && n[0].is_finite() && n[0] > 0.1 {
                gs.font_size = n[0];
                let eff = n[0] * gs.ctm[0].hypot(gs.ctm[1]).max(0.1);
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
        _ => return false,
    }
    true
}
