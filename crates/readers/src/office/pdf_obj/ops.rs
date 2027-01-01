//! Coordinator for page operator summaries, Channel A vectors, annotations, and SHX comments.
use super::*;
use std::collections::{BTreeMap, BTreeSet};

fn read_page_contents_bounded(
    xref: &XRef,
    page: &Dict<'_>,
    budget: &mut dos::DocInflateBudget,
) -> Result<Option<Vec<u8>>> {
    let Some((_, obj)) = resolve_entry(xref, page, b"Contents") else {
        return Ok(None);
    };
    let mut out = Vec::new();
    match obj {
        Object::Stream(s) => {
            let chunk = dos::decode_stream_bounded(&s, budget, false)?;
            out.extend_from_slice(&chunk);
        }
        Object::Array(arr) => {
            let mut count = 0usize;
            for item in arr.raw_iter() {
                count += 1;
                ensure!(count <= 4_096, Error::Limit);
                if let Some((_, Object::Stream(s))) = resolve_maybe(xref, &item) {
                    let chunk = dos::decode_stream_bounded(&s, budget, false)?;
                    ensure!(out.len() + chunk.len() < LIMIT, Error::Limit);
                    out.extend_from_slice(&chunk);
                    out.push(b' ');
                }
            }
        }
        _ => bail!(Error::Ambiguous),
    }
    Ok(Some(out))
}

pub(crate) fn operator_summary_with_budget(
    xref: &XRef,
    page: &Dict<'_>,
    oc: &OcConfig,
    doc_budget: &mut usize,
    shx_comment_count: usize,
) -> Result<Option<Value>> {
    if !page.contains_key(b"Contents") {
        return Ok(None);
    }
    ensure!(*doc_budget > 0, Error::Limit);
    let page_budget = LIMIT.min(*doc_budget);
    let mut state = gstate::ScanState::new(page_budget, shx_comment_count);
    let Some(data) = read_page_contents_bounded(xref, page, &mut state.inflate_budget)? else {
        return Ok(None);
    };
    let res = match get_inherited(xref, page, b"Resources")? {
        Some((_, Object::Dict(d))) => Some(d),
        _ => None,
    };
    let mut active_forms = BTreeSet::new();
    if let Some(pid) = page.obj_id() {
        active_forms.insert(id_of(pid));
    }
    gstate::scan_ops(
        xref,
        res.as_ref(),
        &data,
        0,
        oc,
        Default::default(),
        &mut active_forms,
        &mut state,
    )?;
    let consumed = page_budget.saturating_sub(state.inflate_budget.remaining());
    *doc_budget = doc_budget.saturating_sub(consumed);

    let crop = geometry::geometry(xref, page)?
        .and_then(|g| g.get("crop").cloned())
        .and_then(|v| {
            let a = v.as_array()?;
            Some(vec![
                a.first()?.as_f64()?,
                a.get(1)?.as_f64()?,
                a.get(2)?.as_f64()?,
                a.get(3)?.as_f64()?,
            ])
        });
    let unit = geometry::geometry(xref, page)?
        .and_then(|g| g.get("unit").and_then(Value::as_f64))
        .unwrap_or(1.0);
    let frame = crop
        .as_deref()
        .and_then(|c| gstate::detect_drawing_frame(&state.segments, c));
    let smart_dpi_plan = crop
        .as_deref()
        .map(|c| geometry::plan_smart_dpi_and_tiling(c, unit, state.min_cap_height_pt));
    let seg_json: Vec<Value> = state
        .segments
        .iter()
        .map(gstate::HvSegment::to_json)
        .collect();

    let mut summary = json!({
        "text_ops": state.text_ops,
        "invisible_text_ops": state.invisible_text_ops,
        "clip_text_ops": state.clip_text_ops,
        "low_contrast_text_ops": state.low_contrast_text_ops,
        "clipped_text_ops": state.clipped_text_ops,
        "image_ops": state.image_ops,
        "form_ops": state.form_ops,
        "vector_ops": state.vector_ops,
        "clip_ops": state.clip_ops,
        "hidden_oc_ops": state.hidden_oc_ops,
        "hidden_oc_text_ops": state.hidden_oc_text_ops,
        "xobj_invocations": state.xobj_invocations,
        "vector_only": state.image_ops == 0 && state.vector_ops >= 8,
        "channel_a_status": if state.channel_a_overflow { "unobserved" } else { "ok" },
        "channel_a_segments": seg_json,
    });
    if let Some(cls) = state.tr3_class() {
        summary["tr3_class"] = json!(cls);
    }
    if let Some(f) = frame {
        summary["drawing_frame"] = f;
    }
    if let Some(plan) = smart_dpi_plan {
        summary["smart_dpi_plan"] = plan;
    }
    if !state.gaps.is_empty() {
        summary["gaps"] = json!(state.gaps);
    }
    summary["image_placements"] = Value::Array(state.image_placements);
    Ok(Some(summary))
}

#[cfg(test)]
pub(crate) fn operator_summary(doc: &CosDoc<'_>, page: &Dict<'_>) -> Result<Option<Value>> {
    let oc = oc::oc_config(doc.xref()).unwrap_or_default();
    let mut budget = LIMIT;
    operator_summary_with_budget(doc.xref(), page, &oc, &mut budget, 0)
}

pub(crate) fn annotations_with_oc(
    xref: &XRef,
    page: &Dict<'_>,
    oc: &OcConfig,
) -> Result<Option<Value>> {
    let Some((_, Object::Array(list))) = resolve_entry(xref, page, b"Annots") else {
        return Ok(None);
    };
    let items: Vec<MaybeRef<Object<'_>>> = list.raw_iter().collect();
    ensure!(items.len() <= MAX_ANNOTS, Error::Limit);
    let mut total = 0usize;
    let mut visible = 0usize;
    let mut hidden = 0usize;
    let mut with_text = 0usize;
    let mut with_appearance = 0usize;
    let mut file_attachments = 0usize;
    let mut subtypes = BTreeMap::<String, usize>::new();
    let mut gaps = Vec::<String>::new();
    for item in &items {
        let Some((_, obj)) = resolve_maybe(xref, item) else {
            continue;
        };
        let Some(m) = dict_of_obj(&obj) else {
            continue;
        };
        total += 1;
        let subtype = m
            .get::<Name<'_>>(b"Subtype")
            .map(|n| String::from_utf8_lossy(n.as_ref()).into_owned())
            .unwrap_or_else(|| "Unknown".into());
        *subtypes.entry(subtype.clone()).or_default() += 1;
        let flags = m.get::<i32>(b"F").unwrap_or(0);
        let oc_hidden = oc::is_oc_hidden_dict(xref, m, b"OC", oc, &mut gaps)?;
        if (flags & (0x02 | 0x20)) != 0 || oc_hidden {
            hidden += 1;
        } else {
            visible += 1;
        }
        if let Some(contents) = m.get::<PdfString<'_>>(b"Contents")
            && !contents.as_bytes().is_empty()
        {
            with_text += 1;
        }
        if m.contains_key(b"AP") {
            with_appearance += 1;
        }
        if subtype == "FileAttachment" && m.contains_key(b"FS") {
            file_attachments += 1;
        }
    }
    let (shx_comments, pdfshx_mode) = shx::collect_shx_comments(xref, &items, oc, &mut gaps)?;
    let mut out = json!({
        "total": total,
        "visible": visible,
        "hidden": hidden,
        "with_text": with_text,
        "with_appearance": with_appearance,
        "file_attachments": file_attachments,
        "subtypes": subtypes,
        "pdfshx_mode": pdfshx_mode,
    });
    if !shx_comments.is_empty() {
        out["shx_comments"] = json!(shx_comments);
    }
    if !gaps.is_empty() {
        out["gaps"] = json!(gaps);
    }
    Ok(Some(out))
}

#[cfg(test)]
pub(crate) fn annotations(doc: &CosDoc<'_>, page: &Dict<'_>) -> Result<Option<Value>> {
    let oc = oc::oc_config(doc.xref()).unwrap_or_default();
    annotations_with_oc(doc.xref(), page, &oc)
}
