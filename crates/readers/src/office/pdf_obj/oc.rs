use super::*;

#[derive(Default)]
pub(crate) struct OcConfig {
    pub all: BTreeSet<ObjectId>,
    pub total: usize,
    pub base_off: bool,
    pub on_set: BTreeSet<ObjectId>,
    pub off_set: BTreeSet<ObjectId>,
}

impl OcConfig {
    pub(super) fn is_ocg_hidden(&self, id: ObjectId) -> bool {
        self.off_set.contains(&id) || (self.base_off && !self.on_set.contains(&id))
    }

    pub(super) fn hidden_count(&self) -> usize {
        self.off_set.intersection(&self.all).count()
    }
}

pub(crate) fn oc_config(doc: &Pdf) -> Result<OcConfig> {
    let Ok(catalog) = doc.catalog() else {
        return Ok(OcConfig::default());
    };
    if !catalog.has(b"OCProperties") {
        return Ok(OcConfig::default());
    }
    let props = get(doc, catalog, b"OCProperties")?.as_dict()?;
    let all_ocgs: BTreeSet<ObjectId> = match props.get(b"OCGs") {
        Ok(raw) => collect_refs(doc, raw, MAX_OCGS)?.into_iter().collect(),
        Err(_) => BTreeSet::new(),
    };
    let mut cfg = OcConfig {
        total: all_ocgs.len(),
        all: all_ocgs.clone(),
        ..OcConfig::default()
    };
    if let Ok(default_cfg_obj) = props.get(b"D") {
        let default_cfg = doc.dereference(default_cfg_obj)?.1.as_dict()?;
        let base_state = default_cfg
            .get(b"BaseState")
            .and_then(Object::as_name)
            .unwrap_or(b"ON");
        cfg.base_off = base_state == b"OFF";
        cfg.on_set = match default_cfg.get(b"ON") {
            Ok(raw) => collect_refs(doc, raw, MAX_OCGS)?.into_iter().collect(),
            Err(_) => BTreeSet::new(),
        };
        cfg.off_set = match default_cfg.get(b"OFF") {
            Ok(raw) => collect_refs(doc, raw, MAX_OCGS)?.into_iter().collect(),
            Err(_) => BTreeSet::new(),
        };
        if cfg.base_off {
            for id in &all_ocgs {
                if !cfg.on_set.contains(id) {
                    cfg.off_set.insert(*id);
                }
            }
            cfg.total = all_ocgs.len();
        }
    }
    Ok(cfg)
}

pub(super) fn is_oc_hidden(
    doc: &Pdf,
    raw: &Object,
    cfg: &OcConfig,
    gaps: &mut Vec<String>,
) -> Result<bool> {
    if cfg.total == 0
        && cfg.off_set.is_empty()
        && !cfg.base_off
        && !matches!(raw, Object::Dictionary(_) | Object::Reference(_))
    {
        return Ok(false);
    }
    let (opt_id, obj) = doc.dereference(raw)?;
    if let Ok(m) = obj.as_dict()
        && m.get(b"Type").and_then(Object::as_name).ok() == Some(b"OCMD")
    {
        if m.has(b"VE") {
            let marker = "ocmd_visibility_expression";
            if !gaps.iter().any(|g| g == marker) {
                gaps.push(marker.into());
            }
            return Ok(false);
        }
        let ocgs = match m.get(b"OCGs") {
            Ok(list) => collect_refs(doc, list, MAX_OCGS)?,
            Err(_) => return Ok(false),
        };
        if ocgs.is_empty() {
            return Ok(false);
        }
        let policy = m.get(b"P").and_then(Object::as_name).unwrap_or(b"AnyOn");
        return Ok(match policy {
            b"AllOn" => ocgs.iter().any(|id| cfg.is_ocg_hidden(*id)),
            b"AnyOn" => ocgs.iter().all(|id| cfg.is_ocg_hidden(*id)),
            b"AnyOff" => ocgs.iter().all(|id| !cfg.is_ocg_hidden(*id)),
            b"AllOff" => ocgs.iter().any(|id| !cfg.is_ocg_hidden(*id)),
            _ => false,
        });
    }
    Ok(opt_id.is_some_and(|id| cfg.is_ocg_hidden(id)))
}
