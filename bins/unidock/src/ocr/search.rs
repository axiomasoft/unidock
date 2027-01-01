//! Selection only. Never remove evidence from the stored reply or a raw read.
use serde_json::Value;
use std::collections::HashSet;

/// Keep transport and historical search in sync without forwarding annotation data.
pub(super) fn incomplete_page_metadata(source: &Value) -> bool {
    ["image_gap", "annotation_gap", "annotations"]
        .into_iter()
        .any(|key| source.get(key).is_some())
}

/// The immutable reader record is independent of the renderer and of any
/// historical OCR method. A renderer label alone is not visibility evidence.
fn visible_operators(source: &Value) -> bool {
    let ops = &source["operators"];
    !incomplete_page_metadata(source)
        && source.get("operator_gap").is_none()
        && source
            .get("jbig2_lossy_substitution_risk")
            .is_none_or(|v| v == false)
        && ops["text_ops"].as_u64().is_some_and(|count| count > 0)
        && ops
            .get("gaps")
            .is_none_or(|g| g.as_array().is_some_and(Vec::is_empty))
        && [
            "hidden_oc_text_ops",
            "clip_text_ops",
            "clipped_text_ops",
            "invisible_text_ops",
            "low_contrast_text_ops",
        ]
        .into_iter()
        .all(|field| ops[field].as_u64() == Some(0))
}

fn native_allowed(rows: &[Value], source: &Value) -> bool {
    let region = &rows[0]["observation"];
    let trustworthy = region.get("trust_gates").is_none_or(|g| {
        g["trustworthy"] == true
            && g["suspicious_text_layer"] == false
            && g["failed_gates"].as_array().is_some_and(Vec::is_empty)
    });
    // Both wire versions carry layer warnings in region.gaps. Unknown
    // warnings cannot be interpreted as positive evidence of visibility.
    visible_operators(source)
        && trustworthy
        && region["gaps"].as_array().is_some_and(Vec::is_empty)
        && region
            .get("status")
            .is_some_and(|s| s == "OK" || s == "NATIVE_ONLY")
        && region
            .get("suspicious_text_layer")
            .is_none_or(|s| s == false)
        && region
            .get("jbig2_lossy_substitution_risk")
            .is_none_or(|s| s == false)
        && rows.iter().all(|row| {
            let item = &row["observation"];
            item["kind"] != "native" || item["layer"] == "visible"
        })
}

fn cell_readings(obs: &Value) -> impl Iterator<Item = &Value> {
    ["readings", "secondary_readings"]
        .into_iter()
        .filter_map(|key| obs[key].as_object())
        .flat_map(|map| map.values())
}

fn ocr_text(obs: &Value) -> impl Iterator<Item = &str> {
    // Words and cell readings normally have no native layer marker.
    let unmarked = |v: &Value| v.get("layer").is_none();
    let word = obs["kind"] == "word" && unmarked(obs);
    let cell = obs["kind"] == "cell" && unmarked(obs) && cell_readings(obs).all(unmarked);
    std::iter::once(obs)
        .filter(move |_| word)
        .chain(cell_readings(obs).filter(move |_| cell))
        .filter_map(|item| item["text"].as_str())
}

/// Compute across the entire page before pagination: native records can precede
/// the OCR observation that supersedes the same text on a later chunk.
pub(super) fn hit_layers(
    rows: &[Value],
    needle: &str,
    source: &Value,
) -> Vec<Option<&'static str>> {
    let mut hits = vec![None; rows.len()];
    let mut recognized = HashSet::new();
    for (index, row) in rows.iter().enumerate() {
        for text in ocr_text(&row["observation"]) {
            if text.contains(needle) {
                recognized.insert(text);
                hits[index] = Some("ocr");
            }
        }
    }
    if native_allowed(rows, source) {
        for (index, row) in rows.iter().enumerate() {
            let obs = &row["observation"];
            if obs["kind"] == "native"
                && obs["layer"] == "visible"
                && obs["text"]
                    .as_str()
                    .is_some_and(|text| text.contains(needle) && !recognized.contains(text))
            {
                hits[index] = Some("visible");
            }
        }
    }
    hits
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn observations(v: u8) -> Vec<Value> {
        vec![
            json!({"v":v,"observation":{"kind":"region","gaps":[],"status":"OK"}}),
            json!({"v":v,"observation":{"kind":"native","layer":"visible","text":"probe"}}),
            json!({"v":v,"observation":{"kind":"word","text":"probe word"}}),
            json!({"v":v,"observation":{"kind":"cell","readings":{"ocr":{"text":"probe cell"}}}}),
        ]
    }

    fn clean_page() -> Value {
        json!({"operators": {"text_ops": 1, "hidden_oc_text_ops": 0, "clip_text_ops": 0,
            "clipped_text_ops": 0, "invisible_text_ops": 0, "low_contrast_text_ops": 0}})
    }

    #[test]
    fn stored_native_needs_clean_structural_visibility_even_with_a_clean_reply() {
        let mut sources = vec![Value::Null, json!({}), json!({"operators": {}})];
        for field in [
            "hidden_oc_text_ops",
            "invisible_text_ops",
            "clipped_text_ops",
            "clip_text_ops",
            "low_contrast_text_ops",
        ] {
            let mut page = clean_page();
            page["operators"][field] = json!(1);
            sources.push(page);
        }
        let mut page = clean_page();
        page["operators"]["gaps"] = json!(["oc_property_unresolved"]);
        sources.push(page);
        for (warning, value) in [
            ("annotations", json!({"with_appearance": 1})),
            ("annotation_gap", json!("limit")),
            ("image_gap", json!("invalid")),
        ] {
            let mut page = clean_page();
            page[warning] = value;
            sources.push(page);
        }
        let mut page = clean_page();
        page["operator_gap"] = json!("limit");
        sources.push(page);
        let mut page = clean_page();
        page["jbig2_lossy_substitution_risk"] = json!(true);
        sources.push(page);
        for version in [1, 2] {
            for status in ["OK", "NATIVE_ONLY"] {
                let mut rows = observations(version);
                rows[0]["observation"]["status"] = json!(status);
                for source in &sources {
                    assert_eq!(
                        hit_layers(&rows, "probe", source),
                        [None, None, Some("ocr"), Some("ocr")],
                        "{source}",
                    );
                }
            }
        }
    }

    #[test]
    fn hidden_or_ambiguous_native_is_never_an_ocr_hit() {
        for version in [1, 2] {
            let mut rows = observations(version);
            for layer in [Value::Null, json!("hidden"), json!("unknown"), json!(false)] {
                rows[1]["observation"]["layer"] = layer;
                assert_eq!(
                    hit_layers(&rows, "probe", &clean_page()),
                    [None, None, Some("ocr"), Some("ocr")]
                );
            }
            rows[1]["observation"]
                .as_object_mut()
                .unwrap()
                .remove("layer");
            assert_eq!(hit_layers(&rows, "probe", &clean_page())[1], None);
            rows.push(json!({"observation":{"kind":"native","layer":"visible","text":"probe"}}));
            assert_eq!(hit_layers(&rows, "probe", &clean_page())[4], None);
        }
    }

    #[test]
    fn risky_or_failed_page_does_not_promote_native_text() {
        for version in [1, 2] {
            let mut rows = observations(version);
            for gap in [
                "hidden_layer",
                "suspicious_text_layer",
                "prepared_layers_unresolved",
                "ocr_layers_unresolved",
            ] {
                rows[0]["observation"]["gaps"] = json!([gap]);
                assert_eq!(hit_layers(&rows, "probe", &clean_page())[1], None);
            }
            rows[0]["observation"]["gaps"] = json!([]);
            for status in ["OCR_EMPTY", "RENDER_FAILED", "EMPTY_RENDER"] {
                rows[0]["observation"]["status"] = json!(status);
                assert_eq!(hit_layers(&rows, "probe", &clean_page())[1], None);
            }
            rows[0]["observation"]
                .as_object_mut()
                .unwrap()
                .remove("status");
            assert_eq!(hit_layers(&rows, "probe", &clean_page())[1], None);
            rows[0]["observation"]["status"] = json!("NATIVE_ONLY");
            rows[0]["observation"]["trust_gates"] = json!({"trustworthy":false});
            assert_eq!(hit_layers(&rows, "probe", &clean_page())[1], None);
        }
    }

    #[test]
    fn native_matches_are_distinct_from_ocr_and_duplicate_text_prefers_ocr() {
        for version in [1, 2] {
            let mut rows = observations(version);
            assert_eq!(
                hit_layers(&rows, "probe", &clean_page()),
                [None, Some("visible"), Some("ocr"), Some("ocr")]
            );
            rows[1]["observation"]["text"] = json!("probe word");
            assert_eq!(hit_layers(&rows, "probe", &clean_page())[1], None);
            rows[1]["observation"]["text"] = json!("probe cell");
            assert_eq!(hit_layers(&rows, "probe", &clean_page())[1], None);
            assert_eq!(rows[1]["observation"]["text"], "probe cell");
        }
    }
}
