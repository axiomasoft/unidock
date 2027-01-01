mod placements;
mod traps;

use super::*;
use lopdf::{Dictionary, Document, Object as LObj, Stream as LStream, dictionary};

pub(super) fn to_cos(doc: &mut Document) -> Result<(Vec<u8>, objects::CosDoc<'static>)> {
    let mut raw = Vec::new();
    doc.save_to(&mut raw)?;
    let leaked: &'static [u8] = Box::leak(raw.clone().into_boxed_slice());
    let pdf = Pdf::new(leaked.to_vec()).map_err(|_| anyhow::anyhow!(Error::Unsupported))?;
    Ok((raw, objects::CosDoc { raw: leaked, pdf }))
}

pub(super) fn tree_for<'a>(xref: &'a XRef) -> Tree<'a> {
    Tree {
        xref,
        oc: objects::OcConfig::default(),
        ops_budget: DOC_OPS_BUDGET,
        seen: BTreeSet::new(),
        parts: vec![],
        bytes: 0,
    }
}

pub(super) fn add_single_page(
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
            "50 100 m 350 100 l S ",
            "50 100 m 50 200 l S ",
            "50 120 300 2 re f ",
            "100 100 2 100 re f ",
            "50 150 m 52 150 l S ",
            "50 160 m 120 220 l S ",
            "1 1 1 RG 50 170 m 350 170 l S ",
            "0 0 0 RG 400 20 m 550 20 l S ",
            "400 60 m 550 60 l S ",
            "400 20 m 400 60 l S ",
            "550 20 m 550 60 l S ",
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
