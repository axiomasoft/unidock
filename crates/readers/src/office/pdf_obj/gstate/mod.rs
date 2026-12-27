//! Bounded GState interpreter and Channel A visible H/V segment extractor.

mod path;
mod state;
mod text_oc;

pub(crate) use path::detect_drawing_frame;
pub(crate) use state::{HvSegment, ScanState};

use super::*;
use path::PathBuilder;
use state::{GState, handle_color_and_style, mat_mul};
use std::collections::BTreeSet;
use text_oc::{handle_oc_op, handle_text_op};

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
    let mut path = PathBuilder::default();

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
            b"Do" => handle_do(xref, res, &ops, depth, oc, &gs, active_forms, state)?,
            _ => {
                if handle_color_and_style(op, &ops, res, &mut gs)
                    || handle_oc_op(
                        op,
                        &ops,
                        xref,
                        res,
                        oc,
                        &mut oc_stack,
                        &mut hidden_depth,
                        &mut gs,
                        state,
                    )?
                    || handle_text_op(op, &ops, &mut gs, state)
                {
                    continue;
                }
                path.handle_op(op, &ops, &mut gs, state);
            }
        }
    }
    Ok(())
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
                    let mut v = [0.0f64; 6];
                    let mut count = 0usize;
                    for x in a.iter::<f64>().take(6) {
                        v[count] = x;
                        count += 1;
                    }
                    if count == 6 && v.iter().all(|x| x.is_finite()) {
                        v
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
