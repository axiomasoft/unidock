use super::*;

#[derive(Default)]
pub(super) struct TextPart {
    pub path: String,
    pub records: Vec<Value>,
    pub gap: Option<&'static str>,
    encoding_alternatives: Option<Vec<&'static str>>,
}

impl TextPart {
    pub(super) fn new(path: &str) -> Self {
        Self {
            path: path.to_owned(),
            ..Default::default()
        }
    }

    pub(super) fn encoding_gap(path: &str, alternatives: Vec<&'static str>) -> Self {
        Self {
            gap: Some("encoding_uncertain"),
            encoding_alternatives: Some(alternatives),
            ..Self::new(path)
        }
    }

    pub(super) fn add(&mut self, mut record: Value) -> Result<()> {
        ensure!(self.records.len() < 50000, Error::Limit);
        record["row"] = json!(self.records.len() + 1);
        record["cells"] = json!({});
        record["strings"] = json!({});
        self.records.push(record);
        Ok(())
    }
}

pub(super) fn text(
    fmt: &str,
    inventory: Value,
    mut parts: Vec<TextPart>,
    emit: Option<&mut Emit>,
) -> Result<Value> {
    ensure!((1..=100_000).contains(&parts.len()), Error::Limit);
    let mut loc = vec![];
    for (i, p) in parts.iter().enumerate() {
        let mut locator = json!({"part":format!("part{}",i+1),"format":fmt,"path":p.path,"ordinal":i,"records":p.records.len(),"grouped":true});
        if let Some(alternatives) = &p.encoding_alternatives {
            locator["encoding_check"] = json!({"verified":false, "alternatives":alternatives});
        }
        loc.push(locator);
    }
    loc[0]["package"] = inventory.clone();
    deliver(
        json!({"format":fmt,"inventory":inventory,"sheets":loc}),
        emit,
        |i, _, out| {
            for v in parts[i].records.drain(..) {
                out.push(v)?
            }
            Ok(parts[i].gap)
        },
    )
}

fn source_line_bytes(line: &str, encoding: &str) -> usize {
    match encoding {
        "UTF-8" => line.len(),
        "UTF-16LE" | "UTF-16BE" => line.encode_utf16().count() * 2,
        _ => line.chars().count(),
    }
}

pub fn plain(input: &[u8], emit: Option<&mut Emit>) -> Result<Value> {
    if input.starts_with(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") {
        return binary::compound(input, emit);
    }
    let mut inventory = json!([{"sha":hash(input),"bytes":input.len()}]);
    if input.starts_with(b"{\\rtf") {
        return text("rtf", inventory, rtf::parse(input)?, emit);
    }
    if let Some(_pos) = input
        .get(..input.len().min(1024))
        .and_then(|head| head.windows(5).position(|w| w == b"%PDF-"))
    {
        #[cfg(feature = "pdf")]
        return pdf::read(&input[_pos..], inventory, emit);
        #[cfg(not(feature = "pdf"))]
        bail!(Error::Unsupported);
    }
    let decoded = match encoding::decode_text(input)? {
        encoding::VerificationReceipt::Verified(decoded) => decoded,
        encoding::VerificationReceipt::Uncertain(alternatives) => {
            let bytes = input.strip_prefix(b"\xef\xbb\xbf").unwrap_or(input);
            let fmt = if bytes.trim_ascii_start().starts_with(b"<") {
                "xml"
            } else {
                "txt"
            };
            return text(
                fmt,
                inventory,
                vec![TextPart::encoding_gap("/", alternatives)],
                emit,
            );
        }
    };
    let trimmed = decoded.text.trim_start_matches('\u{feff}').trim_start();
    if trimmed.starts_with('<') {
        let xml_bytes = if decoded.is_utf8_exact {
            input
        } else {
            if let Some(obj) = inventory[0].as_object_mut() {
                obj.insert("range_basis".into(), json!("utf8_transcoded"));
            }
            decoded.text.as_bytes()
        };
        let parts = docx::xml(xml_bytes, "/", false)?;
        if let Some(obj) = inventory[0].as_object_mut() {
            obj.insert("encoding".into(), json!(decoded.encoding));
        }
        return text("xml", inventory, parts, emit);
    }
    let mut offset = 0usize;
    let mut src_offset = if matches!(decoded.encoding, "UTF-16LE" | "UTF-16BE")
        && (input.starts_with(b"\xff\xfe") || input.starts_with(b"\xfe\xff"))
    {
        2usize
    } else {
        0usize
    };
    let mut parts = vec![TextPart::new("/")];
    for line in decoded.text.split_inclusive('\n') {
        if parts.last().is_some_and(|p| p.records.len() == 50_000) {
            ensure!(parts.len() < 100_000, Error::Limit);
            parts.push(TextPart::new("/"));
        }
        let src_len = source_line_bytes(line, decoded.encoding);
        parts.last_mut().context("txt")?.add(json!({
            "range": [offset, offset + line.len()],
            "source_range": [src_offset, src_offset + src_len],
            "encoding": decoded.encoding,
            "text": line,
        }))?;
        offset += line.len();
        src_offset += src_len;
    }
    text("txt", inventory, parts, emit)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encoding_uncertain_never_emits_guessed_text() -> Result<()> {
        let mut mixed = "Привет, мир!".as_bytes().to_vec();
        mixed.push(0xe0);
        let mut damaged = "Привет, мир!".as_bytes().to_vec();
        damaged[5] = 0xff;
        let cases = [
            // Same score for Windows-1251 and IBM866.
            ("tie", vec![0xe0]),
            ("latin-1", b"Pr\xfcfung der Gr\xf6\xdfe".to_vec()),
            ("latin-1-short", b"caf\xe9".to_vec()),
            ("latin-1-xml", b"<a>Pr\xfcfung</a>".to_vec()),
            (
                "shift-jis",
                encoding_rs::SHIFT_JIS
                    .encode("日本語の文章です")
                    .0
                    .into_owned(),
            ),
            (
                "shift-jis-short",
                encoding_rs::SHIFT_JIS.encode("日本語").0.into_owned(),
            ),
            (
                "shift-jis-kana",
                encoding_rs::SHIFT_JIS.encode("あいうえお").0.into_owned(),
            ),
            ("latin-1-long", b"Pr\xfcfung der Gr\xf6\xdfe. ".repeat(128)),
            ("mixed-bom", [b"\xef\xbb\xbf".as_slice(), &mixed].concat()),
            ("mixed", mixed),
            ("damaged", damaged),
        ];
        for (case, input) in cases {
            let mut gaps = vec![];
            let mut blocks = 0;
            let mut receipt = Value::Null;
            plain(
                &input,
                Some(&mut |event| {
                    match event["op"].as_str() {
                        Some("Part") => receipt = event["locator"]["encoding_check"].clone(),
                        Some("Gap") => gaps.push(event["reason"].clone()),
                        Some("Block") => blocks += 1,
                        _ => {}
                    }
                    Ok(())
                }),
            )?;
            assert_eq!(gaps, ["encoding_uncertain"], "{case}");
            assert_eq!(blocks, 0, "{case}");
            assert_eq!(receipt["verified"], false, "{case}");
            assert!(
                receipt["alternatives"]
                    .as_array()
                    .is_some_and(|alts| !alts.is_empty())
            );
        }
        Ok(())
    }
}
