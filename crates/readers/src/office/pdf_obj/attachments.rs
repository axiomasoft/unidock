//! 4-channel PDF attachment collector with 16 MiB quota, name sanitization, and external ref blocking.
use super::*;

pub(crate) struct AttachmentCollector {
    pub files: Vec<Value>,
    pub gaps: Vec<String>,
    pub budget: dos::DocInflateBudget,
    seen_specs: BTreeSet<String>,
}

impl AttachmentCollector {
    pub(crate) fn new() -> Self {
        Self {
            files: Vec::new(),
            gaps: Vec::new(),
            budget: dos::DocInflateBudget::new(dos::FLATE_MAX_DOC_BYTES),
            seen_specs: BTreeSet::new(),
        }
    }

    pub(crate) fn record_filespec(
        &mut self,
        xref: &XRef,
        fs_dict: &Dict<'_>,
        spec_id: Option<ObjId>,
        channel: &str,
        path: &str,
    ) -> Result<()> {
        let dedup_key = spec_id
            .map(|(o, g)| format!("obj:{o}:{g}"))
            .unwrap_or_else(|| format!("path:{channel}:{path}"));
        if !self.seen_specs.insert(dedup_key) {
            return Ok(());
        }
        let fs_type = fs_dict.get::<Name<'_>>(b"FS");
        if fs_type.as_deref() == Some(b"URL") {
            push_gap(&mut self.gaps, "external_file_ref_blocked");
            return Ok(());
        }
        let Some(ef_dict) = get_dict(fs_dict, b"EF") else {
            if fs_dict.contains_key(b"F") || fs_dict.contains_key(b"UF") {
                push_gap(&mut self.gaps, "external_file_ref_blocked");
            }
            if path.contains("/AF[") || fs_dict.contains_key(b"AFRelationship") {
                push_gap(&mut self.gaps, &format!("unresolved:{path}"));
            }
            return Ok(());
        };
        if ef_dict.is_empty() {
            push_gap(&mut self.gaps, &format!("missing EF:{path}"));
            return Ok(());
        }
        let raw_name = fs_dict
            .get::<PdfString<'_>>(b"UF")
            .or_else(|| fs_dict.get::<PdfString<'_>>(b"F"))
            .map(|s| s.as_bytes().to_vec())
            .unwrap_or_default();
        let sanitized = sanitize_attachment_name(&raw_name);
        let relationship = fs_dict
            .get::<Name<'_>>(b"AFRelationship")
            .map(|n| String::from_utf8_lossy(n.as_ref()).into_owned());
        for (key, raw_stream) in ef_dict.entries() {
            if let Some((stream_id, Object::Stream(stream))) = resolve_maybe(xref, &raw_stream) {
                if stream.dict().contains_key(b"F") {
                    let is_ext_filter = matches!(
                        stream.dict().get::<Object<'_>>(b"F"),
                        Some(Object::Dict(_) | Object::String(_))
                    );
                    if is_ext_filter {
                        push_gap(&mut self.gaps, "external_file_ref_blocked");
                        continue;
                    }
                }
                ensure!(self.files.len() < MAX_ATTACHMENTS, Error::Limit);
                let mut stream_budget =
                    dos::DocInflateBudget::new(ATTACHMENT_LIMIT.min(self.budget.remaining()));
                let body = dos::decode_stream_bounded(&stream, &mut stream_budget, false)?;
                ensure!(body.len() <= ATTACHMENT_LIMIT, Error::Limit);
                self.budget.consume(body.len())?;
                let mut entry = json!({
                    "channel": channel,
                    "path": path,
                    "spec": spec_id,
                    "stream": stream_id,
                    "key_hex": hex::encode(key.as_ref()),
                    "name_hex": hex::encode(&raw_name),
                    "sanitized_name": sanitized,
                    "sha": hash(&body),
                    "bytes": body.len(),
                    "gap": body.starts_with(b"PK").then_some("requires_expansion"),
                });
                if let Some(rel) = &relationship {
                    entry["af_relationship"] = json!(rel);
                }
                self.files.push(entry);
            }
        }
        Ok(())
    }

    pub(crate) fn collect_all(&mut self, xref: &XRef, catalog: &Dict<'_>) -> Result<()> {
        // Channel 1: /Names /EmbeddedFiles
        if let Some(names) = get_dict(catalog, b"Names")
            && let Some(ef_tree) = get_dict(&names, b"EmbeddedFiles")
        {
            self.walk_name_tree(xref, &ef_tree, "Catalog/Names/EmbeddedFiles", 0)?;
        }
        // Channel 2: /Collection (PDF Portfolio)
        if let Some(coll) = get_dict(catalog, b"Collection") {
            push_gap(&mut self.gaps, "pdf_collection_portfolio");
            if let Some(d_ref) = coll.get_raw::<Object<'_>>(b"D")
                && let Some((sid, obj)) = resolve_maybe(xref, &d_ref)
                && let Some(d) = dict_of_obj(&obj)
                && d.contains_key(b"EF")
            {
                self.record_filespec(xref, d, sid, "collection", "Catalog/Collection/D")?;
            }
        }
        // Channel 4 (Catalog level): /AF
        if let Some(af_arr) = catalog.get::<Array<'_>>(b"AF") {
            self.walk_af_array(xref, &af_arr, "Catalog/AF")?;
        }
        // Channel 3 (Page level): /Annots /Subtype /FileAttachment + page-level /AF
        if let Some(pages_root) = get_dict(catalog, b"Pages") {
            let mut visited = BTreeSet::new();
            self.walk_pages_for_attachments(xref, &pages_root, 0, &mut visited)?;
        }
        Ok(())
    }

    fn walk_name_tree(
        &mut self,
        xref: &XRef,
        node: &Dict<'_>,
        path: &str,
        depth: usize,
    ) -> Result<()> {
        ensure!(depth <= 32, Error::Limit);
        if let Some(names_arr) = node.get::<Array<'_>>(b"Names") {
            let items: Vec<MaybeRef<Object<'_>>> = names_arr.raw_iter().collect();
            if !items.len().is_multiple_of(2) {
                push_gap(&mut self.gaps, &format!("odd names:{path}"));
            }
            for (idx, chunk) in items.chunks(2).enumerate() {
                if let Some(val) = chunk.get(1)
                    && let Some((sid, obj)) = resolve_maybe(xref, val)
                    && let Some(d) = dict_of_obj(&obj)
                {
                    self.record_filespec(
                        xref,
                        d,
                        sid,
                        "embedded_files",
                        &format!("{path}/Names[{}]", idx * 2 + 1),
                    )?;
                }
            }
        }
        if let Some(kids) = node.get::<Array<'_>>(b"Kids") {
            for (i, kid) in kids.raw_iter().enumerate() {
                if let Some((_, obj)) = resolve_maybe(xref, &kid)
                    && let Some(d) = dict_of_obj(&obj)
                {
                    self.walk_name_tree(xref, d, &format!("{path}/Kids[{i}]"), depth + 1)?;
                }
            }
        }
        Ok(())
    }

    fn walk_af_array(&mut self, xref: &XRef, arr: &Array<'_>, path: &str) -> Result<()> {
        for (i, item) in arr.raw_iter().enumerate() {
            if let Some((sid, obj)) = resolve_maybe(xref, &item)
                && let Some(d) = dict_of_obj(&obj)
            {
                self.record_filespec(xref, d, sid, "associated_files", &format!("{path}[{i}]"))?;
            } else {
                push_gap(&mut self.gaps, &format!("unresolved:{path}[{i}]"));
            }
        }
        Ok(())
    }

    fn walk_pages_for_attachments(
        &mut self,
        xref: &XRef,
        node: &Dict<'_>,
        depth: usize,
        visited: &mut BTreeSet<ObjId>,
    ) -> Result<()> {
        ensure!(depth <= MAX_PAGE_TREE_DEPTH, Error::Limit);
        if let Some(oid) = node.obj_id()
            && !visited.insert(id_of(oid))
        {
            return Ok(());
        }
        if let Some(af_arr) = node.get::<Array<'_>>(b"AF") {
            self.walk_af_array(xref, &af_arr, "Page/AF")?;
        }
        if let Some(annots) = node.get::<Array<'_>>(b"Annots") {
            for (i, item) in annots.raw_iter().enumerate() {
                if let Some((_, obj)) = resolve_maybe(xref, &item)
                    && let Some(d) = dict_of_obj(&obj)
                    && d.get::<Name<'_>>(b"Subtype").as_deref() == Some(b"FileAttachment")
                {
                    if let Some(fs_raw) = d.get_raw::<Object<'_>>(b"FS")
                        && let Some((fs_id, fs_obj)) = resolve_maybe(xref, &fs_raw)
                        && let Some(fs_dict) = dict_of_obj(&fs_obj)
                    {
                        self.record_filespec(
                            xref,
                            fs_dict,
                            fs_id,
                            "file_attachment_annot",
                            &format!("Page/Annots[{i}]/FS"),
                        )?;
                    } else {
                        push_gap(&mut self.gaps, "external_file_ref_blocked");
                    }
                }
            }
        }
        if let Some(kids) = node.get::<Array<'_>>(b"Kids") {
            for kid in kids.raw_iter() {
                if let Some((_, obj)) = resolve_maybe(xref, &kid)
                    && let Some(d) = dict_of_obj(&obj)
                {
                    self.walk_pages_for_attachments(xref, d, depth + 1, visited)?;
                }
            }
        }
        Ok(())
    }
}

/// Sanitizes an untrusted attachment filename against traversal, leading slashes, and control bytes.
pub(crate) fn sanitize_attachment_name(raw: &[u8]) -> String {
    let text = if raw.starts_with(&[0xFE, 0xFF]) {
        let u16s: Vec<u16> = raw[2..]
            .as_chunks::<2>()
            .0
            .iter()
            .map(|c| u16::from_be_bytes([c[0], c[1]]))
            .collect();
        String::from_utf16_lossy(&u16s)
    } else {
        String::from_utf8_lossy(raw).into_owned()
    };
    let normalized = text.replace('\\', "/");
    let leaf = normalized
        .split('/')
        .rfind(|part| !part.is_empty() && *part != "." && *part != "..")
        .unwrap_or("attachment.bin");
    let clean: String = leaf
        .chars()
        .filter(|c| !c.is_control() && *c != '\0')
        .take(200)
        .collect();
    if clean.is_empty() {
        "attachment.bin".into()
    } else {
        clean
    }
}
