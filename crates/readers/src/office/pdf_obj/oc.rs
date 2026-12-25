//! Optional Content Group (OCG) and Membership Dictionary (OCMD /VE) evaluator.
use super::*;

pub(crate) const OCMD_VE_MAX_DEPTH: usize = 32;
pub(crate) const OCMD_VE_MAX_NODES: usize = 256;

#[derive(Default, Clone)]
pub(crate) struct OcConfig {
    pub all: BTreeSet<ObjId>,
    pub total: usize,
    pub base_off: bool,
    pub on_set: BTreeSet<ObjId>,
    pub off_set: BTreeSet<ObjId>,
}

impl OcConfig {
    pub(super) fn is_ocg_hidden(&self, id: ObjId) -> bool {
        self.off_set.contains(&id) || (self.base_off && !self.on_set.contains(&id))
    }

    pub(super) fn hidden_count(&self) -> usize {
        self.off_set.intersection(&self.all).count()
    }
}

pub(crate) fn oc_config(xref: &XRef) -> Result<OcConfig> {
    let Some(catalog) = xref.get::<Dict<'_>>(xref.root_id()) else {
        return Ok(OcConfig::default());
    };
    let Some(props) = get_dict(&catalog, b"OCProperties") else {
        return Ok(OcConfig::default());
    };
    let all_ocgs: BTreeSet<ObjId> = match props.get_raw::<Object<'_>>(b"OCGs") {
        Some(raw) => collect_refs(xref, raw, MAX_OCGS)?.into_iter().collect(),
        None => BTreeSet::new(),
    };
    let mut cfg = OcConfig {
        total: all_ocgs.len(),
        all: all_ocgs.clone(),
        ..OcConfig::default()
    };
    if let Some(default_cfg) = get_dict(&props, b"D") {
        let base_state = default_cfg.get::<Name<'_>>(b"BaseState");
        cfg.base_off = base_state.as_deref() == Some(b"OFF");
        cfg.on_set = match default_cfg.get_raw::<Object<'_>>(b"ON") {
            Some(raw) => collect_refs(xref, raw, MAX_OCGS)?.into_iter().collect(),
            None => BTreeSet::new(),
        };
        cfg.off_set = match default_cfg.get_raw::<Object<'_>>(b"OFF") {
            Some(raw) => collect_refs(xref, raw, MAX_OCGS)?.into_iter().collect(),
            None => BTreeSet::new(),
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

/// Evaluates an ISO 32000-2 §8.11.2.2.2 OCMD visibility expression (`/VE`) array.
/// Returns `true` when content is visible, `false` when hidden.
pub(crate) fn eval_ocmd_ve(
    xref: &XRef,
    ve: &Array<'_>,
    cfg: &OcConfig,
    depth: usize,
    nodes: &mut usize,
) -> Result<bool> {
    ensure!(depth <= OCMD_VE_MAX_DEPTH, Error::Limit);
    *nodes += 1;
    ensure!(*nodes <= OCMD_VE_MAX_NODES, Error::Limit);

    let mut iter = ve.raw_iter();
    let Some(first) = iter.next() else {
        return Ok(true);
    };
    let Some((_, Object::Name(op_name))) = resolve_maybe(xref, &first) else {
        bail!(Error::Ambiguous);
    };
    match op_name.as_ref() {
        b"Not" => {
            let operand = iter
                .next()
                .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
            ensure!(iter.next().is_none(), Error::Ambiguous);
            let visible = eval_ve_operand(xref, operand, cfg, depth + 1, nodes)?;
            Ok(!visible)
        }
        b"And" => {
            let mut result = true;
            for operand in iter {
                let visible = eval_ve_operand(xref, operand, cfg, depth + 1, nodes)?;
                result = result && visible;
            }
            Ok(result)
        }
        b"Or" => {
            let mut has_any = false;
            let mut result = false;
            for operand in iter {
                has_any = true;
                let visible = eval_ve_operand(xref, operand, cfg, depth + 1, nodes)?;
                result = result || visible;
            }
            Ok(if has_any { result } else { true })
        }
        _ => bail!(Error::Ambiguous),
    }
}

fn eval_ve_operand<'a>(
    xref: &'a XRef,
    operand: MaybeRef<Object<'a>>,
    cfg: &OcConfig,
    depth: usize,
    nodes: &mut usize,
) -> Result<bool> {
    ensure!(depth <= OCMD_VE_MAX_DEPTH, Error::Limit);
    *nodes += 1;
    ensure!(*nodes <= OCMD_VE_MAX_NODES, Error::Limit);
    match operand {
        MaybeRef::Ref(r) => {
            let oid = ObjectIdentifier::from(r);
            if let Some(Object::Array(sub_ve)) = xref.get::<Object<'a>>(oid) {
                return eval_ocmd_ve(xref, &sub_ve, cfg, depth + 1, nodes);
            }
            Ok(!cfg.is_ocg_hidden(obj_ref_id(r)))
        }
        MaybeRef::NotRef(Object::Array(sub_ve)) => {
            eval_ocmd_ve(xref, &sub_ve, cfg, depth + 1, nodes)
        }
        MaybeRef::NotRef(Object::Dict(d)) => {
            Ok(!is_oc_dict_hidden(xref, &d, None, cfg, &mut vec![])?)
        }
        MaybeRef::NotRef(Object::Null(_)) => Ok(true),
        _ => bail!(Error::Ambiguous),
    }
}

fn is_oc_dict_hidden(
    xref: &XRef,
    m: &Dict<'_>,
    opt_id: Option<ObjId>,
    cfg: &OcConfig,
    gaps: &mut Vec<String>,
) -> Result<bool> {
    let is_ocmd = m.get::<Name<'_>>(b"Type").as_deref() == Some(b"OCMD")
        || m.contains_key(b"VE")
        || m.contains_key(b"OCGs");
    if is_ocmd {
        if let Some(ve) = m.get::<Array<'_>>(b"VE") {
            let mut nodes = 0usize;
            return match eval_ocmd_ve(xref, &ve, cfg, 0, &mut nodes) {
                Ok(visible) => Ok(!visible),
                Err(e) if Error::from_anyhow(&e) == Some(Error::Limit) => {
                    push_gap(gaps, "ocmd_ve_limit");
                    Err(e)
                }
                Err(_) => {
                    push_gap(gaps, "ocmd_ve_invalid");
                    Ok(false)
                }
            };
        }
        let ocgs = match m.get_raw::<Object<'_>>(b"OCGs") {
            Some(list) => collect_refs(xref, list, MAX_OCGS)?,
            None => return Ok(false),
        };
        if ocgs.is_empty() {
            return Ok(false);
        }
        let policy = m.get::<Name<'_>>(b"P");
        return Ok(match policy.as_deref().unwrap_or(b"AnyOn") {
            b"AllOn" => ocgs.iter().any(|id| cfg.is_ocg_hidden(*id)),
            b"AnyOn" => ocgs.iter().all(|id| cfg.is_ocg_hidden(*id)),
            b"AnyOff" => ocgs.iter().all(|id| !cfg.is_ocg_hidden(*id)),
            b"AllOff" => ocgs.iter().any(|id| !cfg.is_ocg_hidden(*id)),
            _ => false,
        });
    }
    Ok(opt_id.is_some_and(|id| cfg.is_ocg_hidden(id)))
}

pub(super) fn is_oc_hidden_obj<'a>(
    xref: &'a XRef,
    raw: MaybeRef<Object<'a>>,
    cfg: &OcConfig,
    gaps: &mut Vec<String>,
) -> Result<bool> {
    let Some((opt_id, obj)) = resolve_maybe(xref, &raw) else {
        return Ok(false);
    };
    if let Some(m) = dict_of_obj(&obj) {
        return is_oc_dict_hidden(xref, m, opt_id, cfg, gaps);
    }
    Ok(opt_id.is_some_and(|id| cfg.is_ocg_hidden(id)))
}

pub(super) fn is_oc_hidden_dict(
    xref: &XRef,
    dict: &Dict<'_>,
    key: &[u8],
    cfg: &OcConfig,
    gaps: &mut Vec<String>,
) -> Result<bool> {
    let Some(raw) = dict.get_raw::<Object<'_>>(key) else {
        return Ok(false);
    };
    is_oc_hidden_obj(xref, raw, cfg, gaps)
}
