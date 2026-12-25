//! Collector for verified CAD SHX text comments (`PDFSHX=0/1/2`).
use super::*;

pub(crate) fn collect_shx_comments(
    xref: &XRef,
    annots: &[MaybeRef<Object<'_>>],
    oc: &OcConfig,
    gaps: &mut Vec<String>,
) -> Result<(Vec<Value>, u8)> {
    let mut comments = Vec::new();
    let mut has_any_shx = false;
    for raw in annots {
        let Some((_, obj)) = resolve_maybe(xref, raw) else {
            continue;
        };
        let Some(m) = dict_of_obj(&obj) else {
            continue;
        };
        let title = m
            .get::<PdfString<'_>>(b"T")
            .map(|s| pdf_string_to_lossy(&s))
            .unwrap_or_default();
        let subj = m
            .get::<PdfString<'_>>(b"Subj")
            .map(|s| pdf_string_to_lossy(&s))
            .unwrap_or_default();
        if title != "AutoCAD SHX Text" && subj != "AutoCAD SHX Text" {
            continue;
        }
        has_any_shx = true;
        let text = m
            .get::<PdfString<'_>>(b"Contents")
            .map(|s| pdf_string_to_lossy(&s))
            .unwrap_or_default();
        if text.is_empty() {
            continue;
        }
        let flags = m.get::<i32>(b"F").unwrap_or(0);
        let oc_hidden = oc::is_oc_hidden_dict(xref, m, b"OC", oc, gaps)?;
        let visible = (flags & (0x02 | 0x20)) == 0 && !oc_hidden;
        let rect_mpt = m.get::<Rect>(b"Rect").and_then(|r| {
            Some([
                geometry::f64_to_pdf_mpt(r.x0).ok()?,
                geometry::f64_to_pdf_mpt(r.y0).ok()?,
                geometry::f64_to_pdf_mpt(r.x1).ok()?,
                geometry::f64_to_pdf_mpt(r.y1).ok()?,
            ])
        });
        comments.push(json!({
            "text": text,
            "visible": visible,
            "rect_mpt": rect_mpt,
            "source": "AutoCAD SHX Text",
        }));
    }
    let pdfshx_mode = if has_any_shx { 1 } else { 0 };
    Ok((comments, pdfshx_mode))
}
