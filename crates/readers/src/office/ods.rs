use super::*;

pub(super) fn detect_gge_profile(parts: &[TextPart]) -> Option<&'static str> {
    // `xml()` emits records on End tags, so the root element is the final record.
    let root = parts.last()?.records.last()?["tag"].as_str()?;
    let is_gge_root = matches!(
        root,
        "Construction"
            | "ObjectEstimate"
            | "LocalEstimate"
            | "SummaryEstimate"
            | "LocalEstimateBaseIndexMethod"
            | "LocalEstimateResourceIndexMethod"
    );
    if !is_gge_root {
        return None;
    }
    let has_meta_or_version = parts.iter().flat_map(|p| &p.records).any(|r| {
        matches!(r["tag"].as_str(), Some("Meta" | "SchemaVersion"))
            || r["attributes"]["version"].is_string()
    });
    has_meta_or_version.then_some("gge_minstroy_3_01")
}

pub(super) fn ods_parts(pkg: &Package, prefix: &str) -> Result<Vec<TextPart>> {
    let mut parts = vec![];
    for name in ["content.xml", "meta.xml", "styles.xml"] {
        if let Ok(raw) = pkg.get(name) {
            let full = if prefix.is_empty() {
                name.to_owned()
            } else {
                format!("{prefix}#{name}")
            };
            let mut extracted = docx::xml(raw, &full, false)?;
            for p in &mut extracted {
                p.gap = Some("ods_structure_only");
            }
            parts.extend(extracted);
        }
    }
    ensure!(!parts.is_empty(), Error::Ambiguous);
    Ok(parts)
}

pub(crate) fn ods(pkg: &Package, emit: Option<&mut Emit>) -> Result<Value> {
    let parts = ods_parts(pkg, "")?;
    let mut inventory = json!(pkg.inventory);
    if let Some(first) = inventory.get_mut(0)
        && let Some(obj) = first.as_object_mut()
    {
        obj.insert("profile".into(), json!("ods"));
    }
    text("xml", inventory, parts, emit)
}
