use super::*;
use lopdf::dictionary;

fn tree(doc: &Document) -> Tree<'_> {
    Tree {
        doc,
        oc: objects::OcConfig::default(),
        ops_budget: DOC_OPS_BUDGET,
        seen: BTreeSet::new(),
        parts: vec![],
        bytes: 0,
    }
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
        let children = kids
            .into_iter()
            .map(lopdf::Object::Reference)
            .collect::<Vec<_>>();
        doc.add_object(dictionary! {"Type"=>"Pages","Kids"=>children,"Count"=>count,"Rotate"=>-90});
        doc.add_object(dictionary! {"Type"=>"Page","Parent"=>(1,0)});
        let mut t = tree(&doc);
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
    use lopdf::{Object, Stream};
    let mut doc = Document::with_version("1.7");
    let ef_stream = doc.add_object(Stream::new(dictionary! {}, b"PK\x03\x04zip".to_vec()));
    let filespec = doc.add_object(dictionary! {
        "Type" => "Filespec",
        "F" => Object::string_literal("a.zip"),
        "EF" => dictionary! { "F" => ef_stream },
    });
    let unresolved_af = doc.add_object(dictionary! {
        "Type" => "Filespec",
        "AFRelationship" => "Source",
    });
    let form = doc.add_object(Stream::new(
        dictionary! {
            "Type" => "XObject",
            "Subtype" => "Form",
            "BBox" => vec![0.into(), 0.into(), 100.into(), 100.into()],
        },
        b"q 3 Tr (hidden) Tj Q 0 0 10 10 re S 0 0 m 10 10 l 20 0 l 20 20 l S".to_vec(),
    ));
    let content = doc.add_object(Stream::new(
        dictionary! {},
        b"q /F1 Do Q 1 1 m 2 2 l 3 3 l 4 4 l S".to_vec(),
    ));
    let page = doc.add_object(dictionary! {
        "Type" => "Page",
        "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
        "CropBox" => vec![10.into(), 20.into(), 585.into(), 822.into()],
        "Rotate" => 90,
        "UserUnit" => 2,
        "Resources" => dictionary! { "XObject" => dictionary! { "F1" => form } },
        "Contents" => content,
    });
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
    let catalog = doc.add_object(dictionary! {
        "Type" => "Catalog",
        "Pages" => pages,
        "JS" => "app.alert(1)",
        "Names" => dictionary! {
            "EmbeddedFiles" => dictionary! {
                "Names" => vec![Object::string_literal("a.zip"), filespec.into()],
            }
        },
        "AF" => vec![unresolved_af.into()],
    });
    doc.trailer.set("Root", catalog);

    let geo = objects::geometry(&doc, page)?.unwrap();
    assert_eq!(geo["rotate"], 90);
    assert_eq!(geo["unit"], 2.0);
    assert_eq!(geo["crop"], json!([10.0, 20.0, 585.0, 822.0]));

    let inv = objects::inventory(&doc)?;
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

    let ops = objects::operator_summary(&doc, page)?.unwrap();
    assert_eq!(ops["form_ops"], 1);
    assert_eq!(ops["text_ops"], 1);
    assert_eq!(ops["invisible_text_ops"], 1);
    assert_eq!(ops["image_ops"], 0);
    assert_eq!(ops["vector_only"], true);

    // Verify PDF 2.0 offset preamble is accepted through office::plain.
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
    let a = doc.add_object(dictionary! { "Type" => "Catalog" });
    let b = doc.add_object(dictionary! { "Loop" => a });
    doc.objects
        .get_mut(&a)
        .unwrap()
        .as_dict_mut()
        .unwrap()
        .set("Next", b);
    doc.trailer.set("Root", a);
    let inv = objects::inventory(&doc)?;
    assert!(
        inv["gaps"]
            .as_array()
            .unwrap()
            .iter()
            .any(|g| g.as_str().unwrap().starts_with("cycle:"))
    );
    Ok(())
}

#[test]
fn ocg_ocmd_filtering_and_annotations() -> Result<()> {
    use lopdf::{Object, Stream};
    let mut doc = Document::with_version("1.7");
    let ocg_on = doc.add_object(dictionary! { "Type" => "OCG", "Name" => "Visible" });
    let ocg_off = doc.add_object(dictionary! { "Type" => "OCG", "Name" => "Hidden" });
    let ocmd_all_on = doc.add_object(dictionary! {
        "Type" => "OCMD",
        "OCGs" => vec![ocg_on.into(), ocg_off.into()],
        "P" => "AllOn",
    });
    let ocmd_any_on = doc.add_object(dictionary! {
        "Type" => "OCMD",
        "OCGs" => vec![ocg_on.into(), ocg_off.into()],
        "P" => "AnyOn",
    });
    let hidden_form = doc.add_object(Stream::new(
        dictionary! {
            "Type" => "XObject",
            "Subtype" => "Form",
            "BBox" => vec![0.into(), 0.into(), 10.into(), 10.into()],
            "OC" => ocmd_all_on,
        },
        b"(hidden_form) Tj 0 0 10 10 re S".to_vec(),
    ));
    let content = doc.add_object(Stream::new(
        dictionary! {},
        b"/OC /LVis BDC (vis1) Tj EMC /OC /LAny BDC (vis2) Tj EMC /OC /LHid BDC (hid1) Tj 0 0 m 1 1 l S EMC /FHide Do".to_vec(),
    ));
    let annot_vis = doc.add_object(dictionary! {
        "Type" => "Annot",
        "Subtype" => "Text",
        "Contents" => Object::string_literal("note"),
        "AP" => dictionary! {},
    });
    let annot_hid_flag = doc.add_object(dictionary! {
        "Type" => "Annot",
        "Subtype" => "FreeText",
        "F" => 2,
        "Contents" => Object::string_literal("secret"),
    });
    let annot_noview = doc.add_object(dictionary! {
        "Type" => "Annot",
        "Subtype" => "Stamp",
        "F" => 32,
    });
    let annot_oc_hidden = doc.add_object(dictionary! {
        "Type" => "Annot",
        "Subtype" => "FileAttachment",
        "OC" => ocg_off,
        "FS" => dictionary! { "Type" => "Filespec" },
    });
    let page = doc.add_object(dictionary! {
        "Type" => "Page",
        "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
        "Resources" => dictionary! {
            "Properties" => dictionary! {
                "LVis" => ocg_on,
                "LHid" => ocg_off,
                "LAny" => ocmd_any_on,
            },
            "XObject" => dictionary! { "FHide" => hidden_form },
        },
        "Contents" => content,
        "Annots" => vec![annot_vis.into(), annot_hid_flag.into(), annot_noview.into(), annot_oc_hidden.into()],
    });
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
    let catalog = doc.add_object(dictionary! {
        "Type" => "Catalog",
        "Pages" => pages,
        "OCProperties" => dictionary! {
            "OCGs" => vec![ocg_on.into(), ocg_off.into()],
            "D" => dictionary! {
                "BaseState" => "ON",
                "OFF" => vec![ocg_off.into()],
            },
        },
    });
    doc.trailer.set("Root", catalog);

    let inv = objects::inventory(&doc)?;
    assert_eq!(inv["ocg"]["total"], 2);
    assert_eq!(inv["ocg"]["hidden"], 1);

    let ops = objects::operator_summary(&doc, page)?.unwrap();
    assert_eq!(ops["text_ops"], 2);
    assert_eq!(ops["vector_ops"], 0);
    assert_eq!(ops["hidden_oc_text_ops"], 2);
    assert!(ops["hidden_oc_ops"].as_u64().unwrap() >= 6);

    let annots = objects::annotations(&doc, page)?.unwrap();
    assert_eq!(annots["total"], 4);
    assert_eq!(annots["visible"], 1);
    assert_eq!(annots["hidden"], 3);
    assert_eq!(annots["with_text"], 2);
    assert_eq!(annots["with_appearance"], 1);
    assert_eq!(annots["file_attachments"], 1);
    assert_eq!(annots["subtypes"]["FileAttachment"], 1);
    Ok(())
}

#[test]
fn ocg_base_state_off_and_visibility_expression_gap() -> Result<()> {
    use lopdf::{Object, Stream};
    let mut doc = Document::with_version("1.7");
    let ocg_a = doc.add_object(dictionary! { "Type" => "OCG", "Name" => "LayerA" });
    let ocg_b = doc.add_object(dictionary! { "Type" => "OCG", "Name" => "LayerB" });
    let ocmd_ve = doc.add_object(dictionary! {
        "Type" => "OCMD",
        "VE" => vec![Object::Name(b"And".to_vec()), ocg_a.into(), ocg_b.into()],
    });
    let content = doc.add_object(Stream::new(
        dictionary! {},
        b"/OC /LA BDC (on_text) Tj EMC /OC /LB BDC (off_text) Tj EMC /OC /LVE BDC (ve_text) Tj EMC"
            .to_vec(),
    ));
    let page = doc.add_object(dictionary! {
        "Type" => "Page",
        "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
        "Resources" => dictionary! {
            "Properties" => dictionary! { "LA" => ocg_a, "LB" => ocg_b, "LVE" => ocmd_ve },
        },
        "Contents" => content,
    });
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
    let catalog = doc.add_object(dictionary! {
        "Type" => "Catalog",
        "Pages" => pages,
        "OCProperties" => dictionary! {
            "OCGs" => vec![ocg_a.into(), ocg_b.into()],
            "D" => dictionary! {
                "BaseState" => "OFF",
                "ON" => vec![ocg_a.into()],
            },
        },
    });
    doc.trailer.set("Root", catalog);

    let inv = objects::inventory(&doc)?;
    assert_eq!(inv["ocg"]["total"], 2);
    assert_eq!(inv["ocg"]["hidden"], 1);
    assert_eq!(inv["ocg"]["base_state"], "OFF");

    let ops = objects::operator_summary(&doc, page)?.unwrap();
    assert_eq!(ops["text_ops"], 2);
    assert_eq!(ops["hidden_oc_text_ops"], 1);
    assert_eq!(ops["gaps"], json!(["ocmd_visibility_expression"]));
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
        lopdf::Object::Dictionary(dictionary! {
            "Type" => "Pages",
            "Kids" => kids,
            "Count" => 2048,
        }),
    );
    let mut t = tree(&doc);
    t.visit(pages_id, None, 0, 0, None)?;
    assert_eq!(t.parts.len(), 2048);
    Ok(())
}
