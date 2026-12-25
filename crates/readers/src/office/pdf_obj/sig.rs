//! Pure-Rust ASN.1 DER CMS `/Sig` audit, Shadow Attack diff, `AcroForm /V vs /AP`, and safe `XFA`.
use super::*;
use quick_xml::{Reader as XmlReader, events::Event};

const DER_MAX_DEPTH: usize = 16;
const DER_MAX_NODES: usize = 4_096;

#[derive(Debug, Default)]
struct CmsSummary {
    is_signed_data: bool,
    digest_oids: Vec<String>,
    signer_info_count: usize,
    cert_count: usize,
}

fn read_der_tlv(data: &[u8], pos: usize) -> Option<(u8, usize, usize)> {
    let tag = *data.get(pos)?;
    let first_len = *data.get(pos + 1)?;
    if first_len < 0x80 {
        let start = pos + 2;
        let end = start.checked_add(usize::from(first_len))?;
        (end <= data.len()).then_some((tag, start, end))
    } else if first_len == 0x80 {
        // Indefinite BER length unsupported safely -> stop without panic.
        None
    } else {
        let nbytes = usize::from(first_len & 0x7F);
        if nbytes == 0 || nbytes > 4 {
            return None;
        }
        let mut len = 0usize;
        for i in 0..nbytes {
            len = len
                .checked_shl(8)?
                .checked_add(usize::from(*data.get(pos + 2 + i)?))?;
        }
        let start = pos + 2 + nbytes;
        let end = start.checked_add(len)?;
        (end <= data.len()).then_some((tag, start, end))
    }
}

fn decode_oid(bytes: &[u8]) -> Option<String> {
    let first = *bytes.first()?;
    let mut parts = vec![u64::from(first / 40), u64::from(first % 40)];
    let mut val = 0u64;
    for &b in &bytes[1..] {
        val = val.checked_shl(7)?.checked_add(u64::from(b & 0x7F))?;
        if (b & 0x80) == 0 {
            parts.push(val);
            val = 0;
        }
    }
    Some(
        parts
            .iter()
            .map(u64::to_string)
            .collect::<Vec<_>>()
            .join("."),
    )
}

fn walk_cms_der(data: &[u8], depth: usize, nodes: &mut usize, summary: &mut CmsSummary) {
    if depth > DER_MAX_DEPTH || *nodes >= DER_MAX_NODES {
        return;
    }
    let mut pos = 0usize;
    while pos < data.len() && *nodes < DER_MAX_NODES {
        let Some((tag, start, end)) = read_der_tlv(data, pos) else {
            break;
        };
        *nodes += 1;
        let val = &data[start..end];
        if tag == 0x06
            && let Some(oid) = decode_oid(val)
        {
            match oid.as_str() {
                "1.2.840.113549.1.7.2" => summary.is_signed_data = true,
                "2.16.840.1.101.3.4.2.1"
                | "2.16.840.1.101.3.4.2.2"
                | "2.16.840.1.101.3.4.2.3"
                | "1.2.643.7.1.1.2.2"
                | "1.2.643.7.1.1.2.3"
                | "1.3.14.3.2.26"
                    if !summary.digest_oids.contains(&oid) =>
                {
                    summary.digest_oids.push(oid);
                }
                _ => {}
            }
        }
        if tag == 0xA0 && depth == 3 {
            summary.cert_count = count_children(val);
        }
        if tag == 0x31 && depth == 3 {
            // SET OF SignerInfo (approx heuristic after SignedData header).
            let c = count_children(val);
            if c > summary.signer_info_count && !summary.digest_oids.is_empty() {
                summary.signer_info_count = c;
            }
        }
        if (tag & 0x20) != 0 {
            walk_cms_der(val, depth + 1, nodes, summary);
        }
        pos = end;
    }
}

fn count_children(data: &[u8]) -> usize {
    let mut pos = 0usize;
    let mut count = 0usize;
    while pos < data.len() && count < 64 {
        let Some((_, _, end)) = read_der_tlv(data, pos) else {
            break;
        };
        count += 1;
        pos = end;
    }
    count
}

fn parse_cms(contents: &[u8]) -> CmsSummary {
    let mut summary = CmsSummary::default();
    let mut nodes = 0usize;
    if let Some((_, _, end)) = read_der_tlv(contents, 0) {
        walk_cms_der(&contents[..end], 0, &mut nodes, &mut summary);
    }
    summary
}

fn has_shadow_attack_update(trailing: &[u8]) -> bool {
    if trailing.is_empty() {
        return false;
    }
    let trimmed: Vec<u8> = trailing
        .iter()
        .copied()
        .filter(|b| !b.is_ascii_whitespace())
        .collect();
    if trimmed.is_empty() {
        return false;
    }
    let risky = [
        b"/Pages".as_slice(),
        b"/Contents".as_slice(),
        b"/Annots".as_slice(),
        b"/AcroForm".as_slice(),
        b"/Catalog".as_slice(),
    ];
    risky
        .iter()
        .any(|k| trailing.windows(k.len()).any(|w| w == *k))
}

fn audit_sig_dict(raw_pdf: &[u8], sig: &Dict<'_>) -> Value {
    let Some(br_arr) = sig.get::<Array<'_>>(b"ByteRange") else {
        return json!({ "status": "MALFORMED_SIG", "reason": "missing_byte_range" });
    };
    let br: Vec<i64> = br_arr.iter::<i64>().collect();
    if br.len() != 4 || br.iter().any(|&v| v < 0) {
        return json!({ "status": "MALFORMED_SIG", "reason": "invalid_byte_range" });
    }
    let [off0, len0, off1, len1] = [
        br[0] as usize,
        br[1] as usize,
        br[2] as usize,
        br[3] as usize,
    ];
    let gap_start = off0.saturating_add(len0);
    let signed_end = off1.saturating_add(len1);
    if off0 != 0 || gap_start > off1 || signed_end > raw_pdf.len() {
        return json!({
            "status": "MALFORMED_SIG",
            "reason": "byte_range_out_of_bounds",
            "byte_range": br,
        });
    }
    let trailing = &raw_pdf[signed_end..];
    let shadow_attack = has_shadow_attack_update(trailing);
    let cms = sig
        .get::<PdfString<'_>>(b"Contents")
        .map(|s| parse_cms(s.as_bytes()))
        .unwrap_or_default();
    let status = if shadow_attack {
        "SHADOW_ATTACK_SUSPECTED"
    } else if cms.is_signed_data {
        "BYTES_INTACT_NO_TRUST_CHAIN"
    } else {
        "UNVERIFIED_OFFLINE"
    };
    json!({
        "status": status,
        "byte_range": br,
        "trailing_bytes": trailing.len(),
        "shadow_attack_suspected": shadow_attack,
        "cms_signed_data": cms.is_signed_data,
        "digest_oids": cms.digest_oids,
        "signer_info_count": cms.signer_info_count,
        "cert_count": cms.cert_count,
    })
}

fn extract_ap_text_tokens(stream: &Stream<'_>) -> String {
    let mut budget = dos::DocInflateBudget::new(1 << 20);
    let Ok(bytes) = dos::decode_stream_bounded(stream, &mut budget, false) else {
        return String::new();
    };
    let mut parts = Vec::new();
    let mut iter = UntypedIter::new(&bytes);
    while let Some(instr) = iter.next() {
        let op: &[u8] = instr.operator;
        if op == b"Tj" || op == b"'" || op == b"\"" {
            for o in instr.operands() {
                if let Object::String(s) = o {
                    parts.push(pdf_string_to_lossy(s));
                }
            }
        } else if op == b"TJ" {
            for o in instr.operands() {
                if let Object::Array(arr) = o {
                    for elem in arr.raw_iter() {
                        if let MaybeRef::NotRef(Object::String(s)) = elem {
                            parts.push(pdf_string_to_lossy(&s));
                        }
                    }
                }
            }
        }
    }
    parts.join(" ").trim().to_owned()
}

fn audit_xfa(xref: &XRef, acroform: &Dict<'_>, gaps: &mut Vec<String>) -> Value {
    let needs_rendering = xref
        .get::<Dict<'_>>(xref.root_id())
        .and_then(|c| c.get::<bool>(b"NeedsRendering"))
        .unwrap_or(false);
    if needs_rendering {
        push_gap(gaps, "pdf_xfa_dynamic_form");
    }
    let mut datasets_xml = Vec::new();
    if let Some(raw_xfa) = acroform.get_raw::<Object<'_>>(b"XFA") {
        match resolve_maybe(xref, &raw_xfa) {
            Some((_, Object::Stream(s))) => {
                let mut budget = dos::DocInflateBudget::new(4 << 20);
                if let Ok(b) = dos::decode_stream_bounded(&s, &mut budget, false) {
                    datasets_xml.push(b);
                }
            }
            Some((_, Object::Array(arr))) => {
                let items: Vec<MaybeRef<Object<'_>>> = arr.raw_iter().collect();
                for pair in items.chunks(2) {
                    let is_datasets = matches!(
                        pair.first().and_then(|o| resolve_maybe(xref, o)),
                        Some((_, Object::String(s))) if s.as_bytes() == b"datasets"
                    );
                    if is_datasets
                        && let Some(val) = pair.get(1)
                        && let Some((_, Object::Stream(s))) = resolve_maybe(xref, val)
                    {
                        let mut budget = dos::DocInflateBudget::new(4 << 20);
                        if let Ok(b) = dos::decode_stream_bounded(&s, &mut budget, false) {
                            datasets_xml.push(b);
                        }
                    }
                }
            }
            _ => {}
        }
    }
    let mut fields = serde_json::Map::new();
    let mut xxe_blocked = false;
    for xml_bytes in datasets_xml {
        let lower = xml_bytes.to_ascii_lowercase();
        if lower.windows(9).any(|w| w == b"<!doctype") || lower.windows(8).any(|w| w == b"<!entity")
        {
            xxe_blocked = true;
            push_gap(gaps, "xfa_xxe_blocked");
            continue;
        }
        let mut reader = XmlReader::from_reader(xml_bytes.as_slice());
        reader.config_mut().trim_text(true);
        let mut buf = Vec::new();
        let mut cur_tag = String::new();
        loop {
            match reader.read_event_into(&mut buf) {
                Ok(Event::Start(e)) => {
                    cur_tag = e.name().as_ref().to_owned();
                }
                Ok(Event::Text(t)) if !cur_tag.is_empty() && fields.len() < 256 => {
                    let val = t.as_ref().to_owned();
                    if !val.is_empty() {
                        fields.insert(cur_tag.clone(), json!(val));
                    }
                }
                Ok(Event::End(_)) => cur_tag.clear(),
                Ok(Event::Eof) | Err(_) => break,
                _ => {}
            }
            buf.clear();
        }
    }
    json!({
        "present": true,
        "needs_rendering": needs_rendering,
        "xxe_blocked": xxe_blocked,
        "datasets_fields": fields,
    })
}

/// Audits `/Sig` byte ranges + CMS DER, `AcroForm /V vs /AP`, and `XFA` datasets safely.
pub(crate) fn audit_forms_and_sigs(
    doc: &CosDoc<'_>,
    catalog: &Dict<'_>,
    gaps: &mut Vec<String>,
) -> Value {
    let xref = doc.xref();
    let mut signatures = Vec::new();
    let mut field_mismatches = Vec::new();
    let mut xfa_info = Value::Null;

    if let Some(acro) = get_dict(catalog, b"AcroForm") {
        if acro.contains_key(b"XFA") {
            xfa_info = audit_xfa(xref, &acro, gaps);
        }
        if let Some(fields) = acro.get::<Array<'_>>(b"Fields") {
            for (i, item) in fields.raw_iter().enumerate() {
                let Some((_, obj)) = resolve_maybe(xref, &item) else {
                    continue;
                };
                let Some(fdict) = dict_of_obj(&obj) else {
                    continue;
                };
                let ft = fdict.get::<Name<'_>>(b"FT");
                if ft.as_deref() == Some(b"Sig")
                    && let Some(v_dict) = get_dict(fdict, b"V")
                {
                    signatures.push(audit_sig_dict(doc.raw, &v_dict));
                } else if let Some(v_str) = fdict.get::<PdfString<'_>>(b"V") {
                    let v_text = pdf_string_to_lossy(&v_str).trim().to_owned();
                    let ap_stream =
                        get_dict(fdict, b"AP").and_then(|ap| ap.get::<Stream<'_>>(b"N"));
                    if let Some(s) = ap_stream {
                        let ap_text = extract_ap_text_tokens(&s);
                        if !v_text.is_empty() && !ap_text.is_empty() && v_text != ap_text {
                            push_gap(gaps, "acroform_v_ap_mismatch");
                            field_mismatches.push(json!({
                                "field_index": i,
                                "v": v_text,
                                "ap": ap_text,
                            }));
                        }
                    }
                }
            }
        }
    }
    json!({
        "signatures": signatures,
        "field_mismatches": field_mismatches,
        "xfa": xfa_info,
    })
}
