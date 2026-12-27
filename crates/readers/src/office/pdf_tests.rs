use super::*;
use lopdf::{Dictionary, Document, Object as LObj, Stream as LStream, dictionary};

fn to_cos(doc: &mut Document) -> Result<(Vec<u8>, objects::CosDoc<'static>)> {
    let mut raw = Vec::new();
    doc.save_to(&mut raw)?;
    let leaked: &'static [u8] = Box::leak(raw.clone().into_boxed_slice());
    let pdf = Pdf::new(leaked.to_vec()).map_err(|_| anyhow::anyhow!(Error::Unsupported))?;
    Ok((raw, objects::CosDoc { raw: leaked, pdf }))
}

fn tree_for<'a>(xref: &'a XRef) -> Tree<'a> {
    Tree {
        xref,
        oc: objects::OcConfig::default(),
        ops_budget: DOC_OPS_BUDGET,
        seen: BTreeSet::new(),
        parts: vec![],
        bytes: 0,
    }
}

fn add_single_page(
    doc: &mut Document,
    page_dict: Dictionary,
    extra_catalog: Option<Dictionary>,
) -> (lopdf::ObjectId, lopdf::ObjectId) {
    let page = doc.add_object(page_dict);
    let pages = doc.add_object(dictionary! {
        "Type" => "Pages",
        "Kids" => vec![page.into()],
        "Count" => 1,
    });
    doc.objects
        .get_mut(&page)
        .unwrap()
        .as_dict_mut()
        .unwrap()
        .set("Parent", pages);
    let mut catalog = dictionary! {
        "Type" => "Catalog",
        "Pages" => pages,
    };
    if let Some(extra) = extra_catalog {
        for (k, v) in extra.iter() {
            catalog.set(k.clone(), v.clone());
        }
    }
    let cat_id = doc.add_object(catalog);
    doc.trailer.set("Root", cat_id);
    (page, cat_id)
}

#[test]
fn inherited_rotation_and_broken_trees() -> Result<()> {
    for (kids, count, ok) in [
        (vec![(2, 0)], 1, true),
        (vec![(2, 0)], 2, false),
        (vec![(1, 0)], 1, false),
        (vec![(2, 0), (2, 0)], 2, false),
        (vec![(3, 0)], 1, false),
    ] {
        let mut doc = Document::new();
        let children = kids.into_iter().map(LObj::Reference).collect::<Vec<_>>();
        let pages = doc.add_object(
            dictionary! {"Type"=>"Pages","Kids"=>children,"Count"=>count,"Rotate"=>-90},
        );
        doc.add_object(dictionary! {"Type"=>"Page","Parent"=>(1,0)});
        let cat = doc.add_object(dictionary! {"Type"=>"Catalog","Pages"=>pages});
        doc.trailer.set("Root", cat);
        let (_, cos) = to_cos(&mut doc)?;
        let mut t = tree_for(cos.xref());
        assert_eq!(t.visit((1, 0), None, 0, 0, None).is_ok(), ok);
        if ok {
            assert_eq!(t.parts[0].records[0]["rotate"], 270);
            assert_eq!(t.parts[0].gap, Some("pdf_structure_only"));
        }
    }
    Ok(())
}

#[test]
fn geometry_inventory_operators_and_offset_preamble() -> Result<()> {
    let mut doc = Document::with_version("1.7");
    let ef_stream = doc.add_object(LStream::new(dictionary! {}, b"PK\x03\x04zip".to_vec()));
    let filespec = doc.add_object(dictionary! {
        "Type" => "Filespec",
        "F" => LObj::string_literal("a.zip"),
        "EF" => dictionary! { "F" => ef_stream },
    });
    let unresolved_af = doc.add_object(dictionary! {
        "Type" => "Filespec",
        "AFRelationship" => "Source",
    });
    let form = doc.add_object(LStream::new(
        dictionary! {
            "Type" => "XObject",
            "Subtype" => "Form",
            "BBox" => vec![0.into(), 0.into(), 100.into(), 100.into()],
        },
        b"q 3 Tr (hidden) Tj Q 0 0 10 10 re S 0 0 m 10 10 l 20 0 l 20 20 l S".to_vec(),
    ));
    let content = doc.add_object(LStream::new(
        dictionary! {},
        b"q /F1 Do Q 1 1 m 2 2 l 3 3 l 4 4 l S".to_vec(),
    ));
    let (page, _) = add_single_page(
        &mut doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
            "CropBox" => vec![10.into(), 20.into(), 585.into(), 822.into()],
            "Rotate" => 90,
            "UserUnit" => 2,
            "Resources" => dictionary! { "XObject" => dictionary! { "F1" => form } },
            "Contents" => content,
        },
        Some(dictionary! {
            "JS" => "app.alert(1)",
            "Names" => dictionary! {
                "EmbeddedFiles" => dictionary! {
                    "Names" => vec![LObj::string_literal("a.zip"), filespec.into()],
                }
            },
            "AF" => vec![unresolved_af.into()],
        }),
    );

    let (_, cos) = to_cos(&mut doc)?;
    let page_dict: Dict<'_> = cos
        .xref()
        .get(objects::to_oid((page.0 as i32, page.1 as i32)))
        .unwrap();
    let geo = objects::geometry(cos.xref(), &page_dict)?.unwrap();
    assert_eq!(geo["rotate"], 90);
    assert_eq!(geo["unit"], 2.0);
    assert_eq!(geo["crop"], json!([10.0, 20.0, 585.0, 822.0]));

    let inv = objects::inventory(&cos)?;
    assert_eq!(inv["files"].as_array().unwrap().len(), 1);
    assert_eq!(inv["files"][0]["gap"], "requires_expansion");
    assert!(
        inv["flags"]
            .as_array()
            .unwrap()
            .iter()
            .any(|f| f == "Catalog/JS")
    );
    assert!(
        inv["gaps"]
            .as_array()
            .unwrap()
            .iter()
            .any(|g| g.as_str().unwrap().starts_with("unresolved:"))
    );

    let ops = objects::operator_summary(&cos, &page_dict)?.unwrap();
    assert_eq!(ops["form_ops"], 1);
    assert_eq!(ops["text_ops"], 1);
    assert_eq!(ops["invisible_text_ops"], 1);
    assert_eq!(ops["image_ops"], 0);
    assert_eq!(ops["vector_only"], true);
    assert_eq!(ops["tr3_class"], "hidden_text_injection");

    let mut raw = b"preamble-before-header\n".to_vec();
    doc.save_to(&mut raw)?;
    let out = plain(&raw, None)?;
    assert_eq!(out["format"], "pdf");
    assert_eq!(
        out["inventory"][0]["pdf"]["files"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    Ok(())
}

#[test]
fn inventory_detects_catalog_cycle() -> Result<()> {
    let mut doc = Document::with_version("1.7");
    let (a, b) = (doc.new_object_id(), doc.new_object_id());
    let (page, cat) = add_single_page(
        &mut doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
        },
        None,
    );
    let _ = page;
    doc.objects
        .insert(a, LObj::Dictionary(dictionary! { "Loop" => b }));
    doc.objects
        .insert(b, LObj::Dictionary(dictionary! { "Loop" => a }));
    doc.objects
        .get_mut(&cat)
        .unwrap()
        .as_dict_mut()
        .unwrap()
        .set("Next", a);
    let (_, cos) = to_cos(&mut doc)?;
    let inv = objects::inventory(&cos)?;
    assert!(
        inv["gaps"]
            .as_array()
            .unwrap()
            .iter()
            .any(|g| g.as_str().unwrap().starts_with("cycle:")),
        "gaps: {inv}"
    );
    Ok(())
}

#[test]
fn ocg_ocmd_ve_inline_and_bdc_isolation() -> Result<()> {
    let mut doc = Document::with_version("1.7");
    let ocg_a = doc.add_object(dictionary! { "Type" => "OCG", "Name" => "LayerA" });
    let ocg_b = doc.add_object(dictionary! { "Type" => "OCG", "Name" => "LayerB" });
    let ocmd_ve_hidden = doc.add_object(dictionary! {
        "Type" => "OCMD",
        "VE" => vec![LObj::Name(b"And".to_vec()), ocg_a.into(), ocg_b.into()],
    });
    let ocmd_ve_visible = doc.add_object(dictionary! {
        "Type" => "OCMD",
        "VE" => vec![
            LObj::Name(b"And".to_vec()),
            ocg_a.into(),
            vec![LObj::Name(b"Not".to_vec()), ocg_b.into()].into(),
        ],
    });
    // Form leaves an unclosed BDC on a hidden layer — must NOT leak to parent stream!
    let unclosed_bdc_form = doc.add_object(LStream::new(
        dictionary! {
            "Type" => "XObject",
            "Subtype" => "Form",
            "BBox" => vec![0.into(), 0.into(), 100.into(), 100.into()],
            "Resources" => dictionary! { "Properties" => dictionary! { "LB" => ocg_b } },
        },
        b"/OC /LB BDC (inside_unclosed) Tj".to_vec(),
    ));
    let content = doc.add_object(LStream::new(
        dictionary! {},
        b"/OC /LA BDC (on_text) Tj EMC /OC /LB BDC (off_text) Tj EMC /OC /LVEOff BDC (ve_off) Tj EMC /OC /LVEOn BDC (ve_on) Tj EMC /FUnclosed Do (after_form_visible) Tj".to_vec(),
    ));
    let annot_oc_hidden = doc.add_object(dictionary! {
        "Type" => "Annot",
        "Subtype" => "FreeText",
        "OC" => ocmd_ve_hidden,
        "Contents" => LObj::string_literal("hidden_by_ve"),
    });
    let (page, _) = add_single_page(
        &mut doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
            "Resources" => dictionary! {
                "Properties" => dictionary! {
                    "LA" => ocg_a,
                    "LB" => ocg_b,
                    "LVEOff" => ocmd_ve_hidden,
                    "LVEOn" => ocmd_ve_visible,
                },
                "XObject" => dictionary! { "FUnclosed" => unclosed_bdc_form },
            },
            "Contents" => content,
            "Annots" => vec![annot_oc_hidden.into()],
        },
        Some(dictionary! {
            "OCProperties" => dictionary! {
                "OCGs" => vec![ocg_a.into(), ocg_b.into()],
                "D" => dictionary! {
                    "BaseState" => "OFF",
                    "ON" => vec![ocg_a.into()],
                },
            },
        }),
    );

    let (_, cos) = to_cos(&mut doc)?;
    let page_dict: Dict<'_> = cos
        .xref()
        .get(objects::to_oid((page.0 as i32, page.1 as i32)))
        .unwrap();
    let inv = objects::inventory(&cos)?;
    assert_eq!(inv["ocg"]["total"], 2);
    assert_eq!(inv["ocg"]["hidden"], 1);
    assert_eq!(inv["ocg"]["base_state"], "OFF");

    let ops = objects::operator_summary(&cos, &page_dict)?.unwrap();
    // Visible: on_text, ve_on, after_form_visible = 3
    // Hidden: off_text, ve_off, inside_unclosed = 3
    assert_eq!(ops["text_ops"], 3);
    assert_eq!(ops["hidden_oc_text_ops"], 3);
    assert!(
        ops.get("gaps").is_none(),
        "expected zero ocmd_visibility_expression gap: {ops}"
    );

    let annots = objects::annotations(&cos, &page_dict)?.unwrap();
    assert_eq!(annots["hidden"], 1);
    assert_eq!(annots["visible"], 0);
    Ok(())
}

#[test]
fn channel_a_extracts_visible_grid_filters_noise_and_handles_overflow() -> Result<()> {
    let mut doc = Document::with_version("1.7");
    let content = doc.add_object(LStream::new(
        dictionary! {},
        concat!(
            "0 0 0 RG 0 0 0 rg 1 w ",
            "50 100 m 350 100 l S ",          // H stroke (kept)
            "50 100 m 50 200 l S ",           // V stroke (kept)
            "50 120 300 2 re f ",             // H thin_fill (kept)
            "100 100 2 100 re f ",            // V thin_fill (kept)
            "50 150 m 52 150 l S ",           // < 4 pt noise (dropped)
            "50 160 m 120 220 l S ",          // diagonal hatch (dropped)
            "1 1 1 RG 50 170 m 350 170 l S ", // white-on-white (dropped)
            "0 0 0 RG 400 20 m 550 20 l S ",  // corner frame H1
            "400 60 m 550 60 l S ",           // corner frame H2
            "400 20 m 400 60 l S ",           // corner frame V1
            "550 20 m 550 60 l S ",           // corner frame V2
        )
        .as_bytes()
        .to_vec(),
    ));
    let (page, _) = add_single_page(
        &mut doc,
        dictionary! {
            "Type" => "Page",
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
            "Contents" => content,
        },
        None,
    );
    let (_, cos) = to_cos(&mut doc)?;
    let page_dict: Dict<'_> = cos
        .xref()
        .get(objects::to_oid((page.0 as i32, page.1 as i32)))
        .unwrap();
    let ops = objects::operator_summary(&cos, &page_dict)?.unwrap();
    assert_eq!(ops["channel_a_status"], "ok");
    let segs = ops["channel_a_segments"].as_array().unwrap();
    assert_eq!(segs.len(), 8, "segments: {segs:?}");
    assert!(segs.iter().any(|s| s["k"] == "thin_fill" && s["o"] == "H"));
    assert!(segs.iter().any(|s| s["k"] == "stroke" && s["o"] == "V"));
    assert!(ops["drawing_frame"]["bbox_mpt"].is_array());
    Ok(())
}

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

    // Form XObject cycle F1 -> F2 -> F1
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
    let big_body = vec![b'A'; 2 << 20]; // 2 MiB > old 1 MiB limit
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
    // Minimal CMS SignedData DER snippet containing SignedData OID + SHA-256 OID.
    let cms_der: Vec<u8> = vec![
        0x30, 0x18, // SEQUENCE (24 bytes)
        0x06, 0x09, 0x2A, 0x86, 0x48, 0x86, 0xF7, 0x0D, 0x01, 0x07,
        0x02, // SignedData OID (11B)
        0x06, 0x09, 0x60, 0x86, 0x48, 0x01, 0x65, 0x03, 0x04, 0x02, 0x01, // SHA-256 OID (11B)
        0x31, 0x00, // SET (2B)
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
    // Append a trailing incremental update targeting /Pages (Shadow Attack).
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
    // Hex-escaped /Encrypt in trailer and xref stream must be detected.
    assert!(objects::dos::has_trailer_encrypt(
        b"trailer << /#45ncrypt 5 0 R >>"
    ));
    assert!(objects::dos::has_trailer_encrypt(
        b"<< /Type /#58Ref /#45#6e#63rypt 5 0 R >>"
    ));
    assert!(!objects::dos::has_trailer_encrypt(
        b"trailer << /Encrypted false >>"
    ));

    // JBIG2 reserved rc_prefix values 5 and 6 must fail closed.
    let mut doc = Document::with_version("1.7");
    let bad_jbig2 = doc.add_object(LStream::new(
        dictionary! {
            "Type" => "XObject",
            "Subtype" => "Image",
            "Width" => 8,
            "Height" => 8,
            "Filter" => "JBIG2Decode",
        },
        // seg_num=0, flags=0, first_rc = (5 << 5) = 0xA0 (reserved)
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

    // PNG predictor row_bytes exceeding DocInflateBudget fails BEFORE allocation.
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

    // Excessive BMC nesting hits OC_MAX_DEPTH limit; `b` operator closes subpath.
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
    // Open 3-sided rectangle closed via `b` -> closing segment (10,50)->(10,10) must be emitted.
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
