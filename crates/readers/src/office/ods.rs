use super::*;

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
