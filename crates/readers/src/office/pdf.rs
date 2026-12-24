// Physical inventory only. A resource is not evidence that an image was painted.
use super::*;
use lopdf::{Dictionary, Document, ObjectId};
use std::collections::BTreeSet;

fn resources(doc: &Document, dict: &Dictionary) -> Result<Vec<Value>> {
    let mut images = vec![];
    if dict.has(b"XObject") {
        for (name, value) in doc.get_dict_in_dict(dict, b"XObject")?.iter() {
            let id = value.as_reference()?;
            let stream = doc.get_object(id)?.as_stream()?;
            let d = &stream.dict;
            if d.get(b"Subtype")?.as_name()? == b"Image" {
                ensure!(images.len() < 1024 && name.len() <= 256, "limit");
                let w = d.get_deref(b"Width", doc)?.as_i64()?;
                let h = d.get_deref(b"Height", doc)?.as_i64()?;
                ensure!(w > 0 && h > 0, "ambiguous");
                images.push(json!({"resource_hex":hex::encode(name),"object":id,
                    "width":w,"height":h,"encoded_bytes":stream.content.len()}));
            }
        }
    }
    Ok(images)
}

struct Tree<'a> {
    doc: &'a Document,
    seen: BTreeSet<ObjectId>,
    parts: Vec<TextPart>,
    bytes: usize,
}

impl<'a> Tree<'a> {
    fn visit(
        &mut self,
        id: ObjectId,
        parent: Option<ObjectId>,
        depth: usize,
        mut rotate: i64,
        mut dict: Option<&'a Dictionary>,
    ) -> Result<()> {
        ensure!(depth <= 64 && self.seen.len() < 4096, "limit");
        ensure!(self.seen.insert(id), "ambiguous");
        let d = self.doc.get_dictionary(id)?;
        if let Some(p) = parent {
            ensure!(d.get(b"Parent")?.as_reference()? == p, "ambiguous");
        }
        if d.has(b"Rotate") {
            rotate = d.get_deref(b"Rotate", self.doc)?.as_i64()?.rem_euclid(360);
            ensure!(rotate % 90 == 0, "ambiguous");
        }
        if d.has(b"Resources") {
            dict = Some(self.doc.get_dict_in_dict(d, b"Resources")?);
        }
        match d.get(b"Type")?.as_name()? {
            b"Pages" => {
                let before = self.parts.len();
                let kids = d.get_deref(b"Kids", self.doc)?.as_array()?;
                ensure!(!kids.is_empty() && kids.len() <= 1024, "limit");
                for kid in kids {
                    self.visit(kid.as_reference()?, Some(id), depth + 1, rotate, dict)?;
                }
                ensure!(
                    d.get_deref(b"Count", self.doc)?.as_i64()?
                        == (self.parts.len() - before) as i64,
                    "ambiguous"
                );
            }
            b"Page" if parent.is_some() => {
                ensure!(self.parts.len() < 1024 && !d.has(b"Kids"), "limit");
                let page = self.parts.len() + 1;
                let images = dict
                    .map(|r| resources(self.doc, r))
                    .transpose()?
                    .unwrap_or_default();
                let contents = self.doc.get_page_contents(id);
                ensure!(contents.len() <= 4096, "limit");
                for stream in &contents {
                    self.doc.get_object(*stream)?.as_stream()?;
                }
                let mut part = TextPart::new(&format!("/pages/{page}"));
                let row = json!({"page":page,"object":id,"rotate":rotate,"contents":contents,"image_resources":images});
                self.bytes += serde_json::to_vec(&row)?.len();
                ensure!(self.bytes <= 4 << 20, "limit");
                part.add(row)?;
                part.gap = Some("pdf_structure_only");
                self.parts.push(part);
            }
            _ => bail!("ambiguous"),
        }
        Ok(())
    }
}

pub(super) fn read(input: &[u8], inventory: Value, emit: Option<&mut Emit>) -> Result<Value> {
    let doc = Document::load_mem(input).map_err(|_| anyhow::anyhow!("unsupported"))?;
    ensure!(!doc.trailer.has(b"Encrypt"), "unsupported");
    let root = doc.catalog()?.get(b"Pages")?.as_reference()?;
    let mut tree = Tree {
        doc: &doc,
        seen: BTreeSet::new(),
        parts: vec![],
        bytes: 0,
    };
    tree.visit(root, None, 0, 0, None)?;
    text("pdf", inventory, tree.parts, emit)
}

#[cfg(test)]
mod tests {
    use super::*;
    use lopdf::dictionary;
    fn tree(doc: &Document) -> Tree<'_> {
        Tree {
            doc,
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
            doc.add_object(
                dictionary! {"Type"=>"Pages","Kids"=>children,"Count"=>count,"Rotate"=>-90},
            );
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
}
