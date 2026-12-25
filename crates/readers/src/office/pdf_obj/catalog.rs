//! Document-level PDF catalog inventory: 4-channel attachments, security flags, OCG, /Sig, XFA.
use super::*;

#[allow(clippy::too_many_arguments)]
fn scan_flags(
    xref: &XRef,
    dict: &Dict<'_>,
    path: &str,
    depth: usize,
    left: &mut usize,
    visited: &mut BTreeSet<ObjId>,
    flags: &mut Vec<String>,
    gaps: &mut Vec<String>,
) {
    if depth > 16 || *left == 0 || path.len() > 1024 {
        return;
    }
    *left -= 1;
    if let Some(oid) = dict.obj_id()
        && !visited.insert(id_of(oid))
    {
        push_gap(gaps, &format!("cycle:{path}"));
        return;
    }
    for (k, raw_v) in dict.entries() {
        let kb = k.as_ref();
        if matches!(
            kb,
            b"Parent" | b"P" | b"Pg" | b"Prev" | b"EF" | b"Length" | b"Kids"
        ) {
            continue;
        }
        let name = String::from_utf8_lossy(kb);
        if matches!(
            kb,
            b"JS" | b"JavaScript" | b"AcroForm" | b"3DD" | b"SigFlags" | b"OpenAction" | b"AA"
        ) {
            let marker = format!("{path}/{name}");
            if !flags.contains(&marker) {
                flags.push(marker);
            }
        }
        if kb == b"AF"
            && let Some((_, obj)) = resolve_maybe(xref, &raw_v)
            && !matches!(obj, Object::Array(_))
        {
            push_gap(gaps, &format!("bad AF:{path}"));
        }
        if let Some((_, obj)) = resolve_maybe(xref, &raw_v) {
            match obj {
                Object::Dict(d) => {
                    scan_flags(
                        xref,
                        &d,
                        &format!("{path}/{name}"),
                        depth + 1,
                        left,
                        visited,
                        flags,
                        gaps,
                    );
                }
                Object::Array(arr) if depth < 6 => {
                    for (i, item) in arr.raw_iter().enumerate() {
                        if let Some((_, Object::Dict(d))) = resolve_maybe(xref, &item) {
                            scan_flags(
                                xref,
                                &d,
                                &format!("{path}/{name}[{i}]"),
                                depth + 1,
                                left,
                                visited,
                                flags,
                                gaps,
                            );
                        }
                    }
                }
                _ => {}
            }
        }
    }
}

pub(crate) fn inventory(doc: &CosDoc<'_>) -> Result<Value> {
    let xref = doc.xref();
    let mut attachments = attachments::AttachmentCollector::new();
    let mut flags = Vec::new();
    let mut gaps = Vec::new();

    let mut form_sig_audit = Value::Null;
    if let Some(catalog) = doc.catalog() {
        let mut left = 25_000usize;
        let mut visited = BTreeSet::new();
        scan_flags(
            xref,
            &catalog,
            "Catalog",
            0,
            &mut left,
            &mut visited,
            &mut flags,
            &mut gaps,
        );
        if let Err(e) = attachments.collect_all(xref, &catalog) {
            if Error::from_anyhow(&e) == Some(Error::Limit) {
                push_gap(&mut gaps, "attachment_limit");
            } else {
                push_gap(&mut gaps, "incomplete_branch");
            }
        }
        form_sig_audit = sig::audit_forms_and_sigs(doc, &catalog, &mut gaps);
    } else {
        push_gap(&mut gaps, "incomplete_branch");
    }
    for g in attachments.gaps {
        push_gap(&mut gaps, &g);
    }

    let mut out = json!({
        "files": attachments.files,
        "flags": flags,
        "gaps": gaps,
        "forms_and_sigs": form_sig_audit,
    });
    match oc::oc_config(xref) {
        Ok(cfg) if cfg.total > 0 => {
            out["ocg"] = json!({
                "total": cfg.total,
                "hidden": cfg.hidden_count(),
                "base_state": if cfg.base_off { "OFF" } else { "ON" },
            });
        }
        Ok(_) => {}
        Err(_) => {
            out["gaps"]
                .as_array_mut()
                .unwrap()
                .push(json!("oc_properties_invalid"));
        }
    }
    Ok(out)
}
