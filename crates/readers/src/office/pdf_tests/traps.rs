use super::super::*;
use super::{add_single_page, to_cos, tree_for};
use lopdf::{Document, Object as LObj, Stream as LStream, dictionary};

#[test]
fn dos_flate_bomb_and_xobject_cycle_rejected_fast() -> Result<()> {
    use flate2::{Compression, write::ZlibEncoder};
    use std::io::Write;
    let zeros = vec![0u8; 18 << 20];
    let mut enc = ZlibEncoder::new(Vec::new(), Compression::fast());
    enc.write_all(&zeros)?;
    let compressed = enc.finish()?;

    let mut bomb_doc = Document::with_version("1.7");
    let bomb_stream = bomb_doc.add_object(LStream::new(
        dictionary! { "Filter" => "FlateDecode" },
        compressed,
    ));
    add_single_page(
        &mut bomb_doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
            "Contents" => bomb_stream,
        },
        None,
    );
    let mut raw = Vec::new();
    bomb_doc.save_to(&mut raw)?;
    let out = plain(&raw, None)?;
    assert_eq!(out["sheets"][0]["records"], 1);
    let mut gap = None;
    plain(
        &raw,
        Some(&mut |ev| {
            if ev["op"] == "Block" {
                for r in unidock_model::records(&ev["data"]) {
                    gap = r.get("operator_gap").cloned();
                }
            }
            Ok(())
        }),
    )?;
    assert_eq!(gap, Some(json!("limit")));

    let mut cyc_doc = Document::with_version("1.7");
    let f1 = cyc_doc.new_object_id();
    let f2 = cyc_doc.new_object_id();
    cyc_doc.objects.insert(
        f1,
        LObj::Stream(LStream::new(
            dictionary! {
                "Type" => "XObject",
                "Subtype" => "Form",
                "BBox" => vec![0.into(), 0.into(), 10.into(), 10.into()],
                "Resources" => dictionary! { "XObject" => dictionary! { "F2" => f2 } },
            },
            b"/F2 Do".to_vec(),
        )),
    );
    cyc_doc.objects.insert(
        f2,
        LObj::Stream(LStream::new(
            dictionary! {
                "Type" => "XObject",
                "Subtype" => "Form",
                "BBox" => vec![0.into(), 0.into(), 10.into(), 10.into()],
                "Resources" => dictionary! { "XObject" => dictionary! { "F1" => f1 } },
            },
            b"/F1 Do".to_vec(),
        )),
    );
    let content = cyc_doc.add_object(LStream::new(dictionary! {}, b"/F1 Do".to_vec()));
    let (page, _) = add_single_page(
        &mut cyc_doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
            "Resources" => dictionary! { "XObject" => dictionary! { "F1" => f1 } },
            "Contents" => content,
        },
        None,
    );
    let (_, cos) = to_cos(&mut cyc_doc)?;
    let page_dict: Dict<'_> = cos
        .xref()
        .get(objects::to_oid((page.0 as i32, page.1 as i32)))
        .unwrap();
    let err = objects::operator_summary(&cos, &page_dict).unwrap_err();
    assert_eq!(Error::from_anyhow(&err), Some(Error::Limit));
    Ok(())
}

#[test]
fn attachment_limit_16mib_sanitization_and_external_ref_blocked() -> Result<()> {
    let mut doc = Document::with_version("1.7");
    let big_body = vec![b'A'; 2 << 20];
    let ef_stream = doc.add_object(LStream::new(dictionary! {}, big_body));
    let fs_big = doc.add_object(dictionary! {
        "Type" => "Filespec",
        "F" => LObj::string_literal("../../nested/report.bin"),
        "EF" => dictionary! { "F" => ef_stream },
    });
    let fs_ext = doc.add_object(dictionary! {
        "Type" => "Filespec",
        "F" => LObj::string_literal("http://evil.invalid/leak.pdf"),
        "FS" => "URL",
    });
    let annot_att = doc.add_object(dictionary! {
        "Type" => "Annot",
        "Subtype" => "FileAttachment",
        "FS" => fs_ext,
    });
    let shx_annot = doc.add_object(dictionary! {
        "Type" => "Annot",
        "Subtype" => "Text",
        "T" => LObj::string_literal("AutoCAD SHX Text"),
        "Contents" => LObj::string_literal("D100"),
        "Rect" => vec![10.into(), 20.into(), 50.into(), 40.into()],
    });
    let (page, _) = add_single_page(
        &mut doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
            "Annots" => vec![annot_att.into(), shx_annot.into()],
        },
        Some(dictionary! {
            "Names" => dictionary! {
                "EmbeddedFiles" => dictionary! {
                    "Names" => vec![LObj::string_literal("big"), fs_big.into()],
                }
            },
        }),
    );
    let (_, cos) = to_cos(&mut doc)?;
    let inv = objects::inventory(&cos)?;
    let files = inv["files"].as_array().unwrap();
    assert_eq!(files.len(), 1);
    assert_eq!(files[0]["bytes"], 2 << 20);
    assert_eq!(files[0]["sanitized_name"], "report.bin");
    assert!(
        inv["gaps"]
            .as_array()
            .unwrap()
            .iter()
            .any(|g| g == "external_file_ref_blocked")
    );
    let page_dict: Dict<'_> = cos
        .xref()
        .get(objects::to_oid((page.0 as i32, page.1 as i32)))
        .unwrap();
    let annots = objects::annotations(&cos, &page_dict)?.unwrap();
    assert_eq!(annots["pdfshx_mode"], 1);
    assert_eq!(annots["shx_comments"][0]["text"], "D100");
    Ok(())
}

#[test]
fn sig_shadow_attack_acroform_mismatch_and_xfa_xxe() -> Result<()> {
    let cms_der: Vec<u8> = vec![
        0x30, 0x18, 0x06, 0x09, 0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x07, 0x02, 0x06, 0x09,
        0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x02, 0x01, 0x31, 0x00,
    ];
    let mut doc = Document::with_version("1.7");
    let ap_n = doc.add_object(LStream::new(dictionary! {}, b"(VISUAL_VALUE) Tj".to_vec()));
    let xfa_ds = doc.add_object(LStream::new(
        dictionary! {},
        b"<!DOCTYPE x [<!ENTITY e SYSTEM \"file:///etc/passwd\">]><data>&e;</data>".to_vec(),
    ));
    let sig_val = doc.add_object(dictionary! {
        "Type" => "Sig",
        "ByteRange" => vec![0.into(), 100.into(), 110.into(), 50.into()],
        "Contents" => LObj::String(cms_der, lopdf::StringFormat::Hexadecimal),
    });
    let sig_field = doc.add_object(dictionary! { "FT" => "Sig", "V" => sig_val });
    let txt_field = doc.add_object(dictionary! {
        "FT" => "Tx",
        "V" => LObj::string_literal("HIDDEN_VALUE"),
        "AP" => dictionary! { "N" => ap_n },
    });
    add_single_page(
        &mut doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
        },
        Some(dictionary! {
            "NeedsRendering" => true,
            "AcroForm" => dictionary! {
                "Fields" => vec![sig_field.into(), txt_field.into()],
                "XFA" => vec![LObj::string_literal("datasets"), xfa_ds.into()],
            },
        }),
    );
    let mut raw = Vec::new();
    doc.save_to(&mut raw)?;
    raw.extend_from_slice(b"\n%%EOF\n99 0 obj << /Type /Pages >> endobj\n");
    let pdf = Pdf::new(raw.clone()).map_err(|_| anyhow::anyhow!(Error::Unsupported))?;
    let cos = objects::CosDoc { raw: &raw, pdf };
    let inv = objects::inventory(&cos)?;
    let sigs = inv["forms_and_sigs"]["signatures"].as_array().unwrap();
    assert_eq!(sigs[0]["status"], "SHADOW_ATTACK_SUSPECTED");
    assert_eq!(sigs[0]["cms_signed_data"], true);
    let gaps = inv["gaps"].as_array().unwrap();
    assert!(gaps.iter().any(|g| g == "acroform_v_ap_mismatch"));
    assert!(gaps.iter().any(|g| g == "pdf_xfa_dynamic_form"));
    assert!(gaps.iter().any(|g| g == "xfa_xxe_blocked"));
    Ok(())
}

#[test]
fn parses_pdf_with_2048_pages_above_legacy_1024_ceiling() -> Result<()> {
    let mut doc = Document::with_version("1.7");
    let pages_id = doc.new_object_id();
    let mut kids = Vec::with_capacity(2048);
    for _ in 0..2048 {
        let p = doc.add_object(dictionary! {
            "Type" => "Page",
            "Parent" => pages_id,
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
        });
        kids.push(p.into());
    }
    doc.objects.insert(
        pages_id,
        LObj::Dictionary(dictionary! {
            "Type" => "Pages",
            "Kids" => kids,
            "Count" => 2048,
        }),
    );
    let cat = doc.add_object(dictionary! { "Type" => "Catalog", "Pages" => pages_id });
    doc.trailer.set("Root", cat);
    let (_, cos) = to_cos(&mut doc)?;
    let mut t = tree_for(cos.xref());
    t.visit((pages_id.0 as i32, pages_id.1 as i32), None, 0, 0, None)?;
    assert_eq!(t.parts.len(), 2048);
    Ok(())
}

#[test]
fn pdf_hardening_hex_encrypt_jbig2_reserved_oc_depth_and_close_fill_stroke() -> Result<()> {
    assert!(objects::dos::has_trailer_encrypt(
        b"trailer << /#45ncrypt 5 0 R >>"
    ));
    assert!(objects::dos::has_trailer_encrypt(
        b"<< /Type /#58Ref /#45#6e#63rypt 5 0 R >>"
    ));
    assert!(!objects::dos::has_trailer_encrypt(
        b"trailer << /Encrypted false >>"
    ));

    let mut doc = Document::with_version("1.7");
    let bad_jbig2 = doc.add_object(LStream::new(
        dictionary! {
            "Type" => "XObject",
            "Subtype" => "Image",
            "Width" => 8,
            "Height" => 8,
            "Filter" => "JBIG2Decode",
        },
        vec![0, 0, 0, 0, 0, 0xA0, 0, 0, 0, 0],
    ));
    add_single_page(
        &mut doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 100.into(), 100.into()],
            "Resources" => dictionary! { "XObject" => dictionary! { "Im0" => bad_jbig2 } },
        },
        None,
    );
    let (_, cos) = to_cos(&mut doc)?;
    let stream: Stream<'_> = cos
        .xref()
        .get(objects::to_oid((bad_jbig2.0 as i32, bad_jbig2.1 as i32)))
        .unwrap();
    let err = objects::dos::prescan_jbig2(&stream, 8, 8, None).unwrap_err();
    assert_eq!(Error::from_anyhow(&err), Some(Error::Ambiguous));

    use flate2::{Compression, write::ZlibEncoder};
    use std::io::Write;
    let mut enc = ZlibEncoder::new(Vec::new(), Compression::fast());
    enc.write_all(&[0u8, 1, 2, 3])?;
    let small_flate = enc.finish()?;
    let mut pred_doc = Document::with_version("1.7");
    let pred_stream = pred_doc.add_object(LStream::new(
        dictionary! {
            "Filter" => "FlateDecode",
            "DecodeParms" => dictionary! { "Predictor" => 12, "Columns" => 10_000 },
        },
        small_flate,
    ));
    add_single_page(
        &mut pred_doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 100.into(), 100.into()],
            "Contents" => pred_stream,
        },
        None,
    );
    let (_, pred_cos) = to_cos(&mut pred_doc)?;
    let ps: Stream<'_> = pred_cos
        .xref()
        .get(objects::to_oid((
            pred_stream.0 as i32,
            pred_stream.1 as i32,
        )))
        .unwrap();
    let mut tight_budget = objects::dos::DocInflateBudget::new(1024);
    let pred_err = objects::dos::decode_stream_bounded(&ps, &mut tight_budget, false).unwrap_err();
    assert_eq!(Error::from_anyhow(&pred_err), Some(Error::Limit));

    let mut g_doc = Document::with_version("1.7");
    let deep_bmc = "/Tag BMC ".repeat(objects::dos::OC_MAX_DEPTH + 2);
    let deep_content = g_doc.add_object(LStream::new(dictionary! {}, deep_bmc.into_bytes()));
    let (deep_page, _) = add_single_page(
        &mut g_doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
            "Contents" => deep_content,
        },
        None,
    );
    let (_, g_cos) = to_cos(&mut g_doc)?;
    let pd: Dict<'_> = g_cos
        .xref()
        .get(objects::to_oid((deep_page.0 as i32, deep_page.1 as i32)))
        .unwrap();
    let depth_err = objects::operator_summary(&g_cos, &pd).unwrap_err();
    assert_eq!(Error::from_anyhow(&depth_err), Some(Error::Limit));

    let mut b_doc = Document::with_version("1.7");
    let b_content = b_doc.add_object(LStream::new(
        dictionary! {},
        b"0 0 0 RG 1 w 10 10 m 100 10 l 100 50 l 10 50 l b".to_vec(),
    ));
    let (b_page, _) = add_single_page(
        &mut b_doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
            "Contents" => b_content,
        },
        None,
    );
    let (_, b_cos) = to_cos(&mut b_doc)?;
    let b_pd: Dict<'_> = b_cos
        .xref()
        .get(objects::to_oid((b_page.0 as i32, b_page.1 as i32)))
        .unwrap();
    let b_ops = objects::operator_summary(&b_cos, &b_pd)?.unwrap();
    assert_eq!(b_ops["channel_a_segments"].as_array().unwrap().len(), 4);
    Ok(())
}
