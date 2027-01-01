use super::*;

fn placements(content: &[u8], matrix: &[i32], width: i32) -> Result<Value> {
    let mut doc = Document::with_version("1.7");
    let image = doc.add_object(LStream::new(
        dictionary! {"Type"=>"XObject", "Subtype"=>"Image", "Width"=>width, "Height"=>3,
        "BitsPerComponent"=>8, "ColorSpace"=>"DeviceGray"},
        vec![0; 6],
    ));
    let form = doc.add_object(LStream::new(
        dictionary! {"Type"=>"XObject", "Subtype"=>"Form",
        "BBox"=>vec![0.into(),0.into(),1.into(),1.into()],
        "Matrix"=>matrix.iter().copied().map(LObj::from).collect::<Vec<_>>(),
        "Resources"=>dictionary!{"XObject"=>dictionary!{"Im"=>image}}},
        b"/Im Do".to_vec(),
    ));
    let layer = doc.add_object(dictionary! {"Type"=>"OCG", "Name"=>"Hidden"});
    let unregistered = doc.add_object(dictionary! {"Type"=>"OCG", "Name"=>"OutsideCatalog"});
    let broken_form = doc.add_object(LStream::new(
        dictionary! {"Type"=>"XObject", "Subtype"=>"Form", "Resources"=>42},
        b"/Im Do".to_vec(),
    ));
    let stream = doc.add_object(LStream::new(dictionary! {}, content.to_vec()));
    let (page, _) = add_single_page(
        &mut doc,
        dictionary! {
            "Type"=>"Page", "MediaBox"=>vec![0.into(),0.into(),595.into(),842.into()],
            "Contents"=>stream, "Resources"=>dictionary!{
                "XObject"=>dictionary!{"Im"=>image, "F"=>form, "BadForm"=>broken_form},
                "Properties"=>dictionary!{"Hide"=>layer,"Missing"=>unregistered,
                    "Bad"=>dictionary!{},"NonOc"=>dictionary!{"Type"=>"ExtGState"},
                    "Membership"=>dictionary!{"Type"=>"OCMD","OCGs"=>vec![unregistered.into()]},
                    "Expr"=>dictionary!{"Type"=>"OCMD","VE"=>vec![LObj::Name(b"Not".to_vec()),unregistered.into()]},
                },
            },
        },
        Some(
            dictionary! {"OCProperties"=>dictionary!{"OCGs"=>vec![layer.into()],
            "D"=>dictionary!{"OFF"=>vec![layer.into()]}}},
        ),
    );
    let (_, cos) = to_cos(&mut doc)?;
    let pd: Dict<'_> = cos
        .xref()
        .get(objects::to_oid((page.0 as i32, page.1 as i32)))
        .unwrap();
    Ok(objects::operator_summary(&cos, &pd)?.unwrap())
}

#[test]
fn placements_follow_do_order_and_form_transform() -> Result<()> {
    let ops = placements(
        b"q 20 0 0 30 5 6 cm /Im Do Q /OC /Hide BDC /F Do EMC q 10 0 0 10 2 3 cm /F Do Q",
        &[2, 0, 0, 3, 1, 4],
        2,
    )?;
    assert_eq!(ops["image_ops"], 2);
    assert_eq!(
        ops["image_placements"],
        json!([
            {"object":[1,0],"width":2,"height":3,"ctm":[20.,0.,0.,30.,5.,6.],"ordinal":1},
            {"object":[1,0],"width":2,"height":3,"ctm":[20.,0.,0.,30.,12.,43.],"ordinal":3},
        ])
    );
    assert_eq!(ops["gaps"], json!(["image_placement_hidden"]));
    Ok(())
}

#[test]
fn placements_reject_bad_transforms_and_dimensions() -> Result<()> {
    let ops = placements(
        b"q 1 1 1 1 0 0 cm /Im Do Q q 1 0 cm /F Do Q /F Do /Im Do",
        &[1, 0],
        2,
    )?;
    assert_eq!(ops["image_placements"].as_array().unwrap().len(), 1);
    assert_eq!(ops["image_placements"][0]["ordinal"], 4);
    assert_eq!(ops["gaps"], json!(["image_placement_unresolved"]));
    for width in [0, -1, i32::MAX] {
        let ops = placements(b"/Im Do", &[], width)?;
        assert_eq!(ops["image_placements"], json!([]));
        assert_eq!(ops["gaps"], json!(["image_placement_unresolved"]));
    }
    Ok(())
}

#[test]
fn placements_stop_at_the_page_limit() -> Result<()> {
    let ops = placements(&b"/Im Do ".repeat(MAX_PAGE_IMAGES + 2), &[], 2)?;
    assert_eq!(ops["image_ops"], MAX_PAGE_IMAGES + 2);
    assert_eq!(
        ops["image_placements"].as_array().unwrap().len(),
        MAX_PAGE_IMAGES
    );
    assert_eq!(ops["gaps"], json!(["image_placement_limit"]));
    Ok(())
}

#[test]
fn placements_skip_unknown_layers_clipped_and_out_of_bounds_images() -> Result<()> {
    let ops = placements(
        b"/OC /Unknown BDC /Im Do EMC q 10 10 5 5 re W n /Im Do Q q 1 0 0 1 1000000000 0 cm /Im Do Q /Im Do",
        &[], 2)?;
    assert_eq!(ops["image_placements"].as_array().unwrap().len(), 1);
    assert_eq!(ops["image_placements"][0]["ordinal"], 4);
    for marker in [
        "oc_property_unresolved",
        "image_placement_hidden",
        "image_placement_unresolved",
    ] {
        assert!(ops["gaps"].as_array().unwrap().contains(&json!(marker)));
    }
    Ok(())
}

#[test]
fn unknown_oc_properties_do_not_publish_text_or_placements() -> Result<()> {
    for name in ["Bad", "NonOc", "Missing", "Membership", "Expr"] {
        let data = format!("/OC /{name} BDC (outside) Tj /Im Do EMC (visible) Tj /Im Do");
        let ops = placements(data.as_bytes(), &[], 2)?;
        assert_eq!(ops["hidden_oc_text_ops"], 1, "{name}");
        assert_eq!(ops["text_ops"], 1, "{name}");
        assert_eq!(ops["image_placements"].as_array().unwrap().len(), 1);
        assert_eq!(ops["image_placements"][0]["ordinal"], 2);
        let reason = if name == "Expr" {
            "ocmd_ve_invalid"
        } else {
            "oc_property_unresolved"
        };
        assert!(ops["gaps"].as_array().unwrap().contains(&json!(reason)));
    }
    Ok(())
}

#[test]
fn broken_resources_do_not_inherit_the_parent_image() -> Result<()> {
    let ops = placements(b"/BadForm Do /Im Do", &[], 2)?;
    assert_eq!(ops["image_placements"].as_array().unwrap().len(), 1);
    assert_eq!(ops["gaps"], json!(["image_placement_unresolved"]));
    Ok(())
}
