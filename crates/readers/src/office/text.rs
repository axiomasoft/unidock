use super::*;

enum EncodingCheck {
    Heuristic(&'static str),
    Uncertain(Vec<&'static str>),
}

#[derive(Default)]
pub(super) struct TextPart {
    pub path: String,
    pub records: Vec<Value>,
    pub gap: Option<&'static str>,
    encoding_check: Option<EncodingCheck>,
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
            encoding_check: Some(EncodingCheck::Uncertain(alternatives)),
            ..Self::new(path)
        }
    }

    pub(super) fn note_encoding(&mut self, decoded: &encoding::DecodedText) {
        if decoded.is_heuristic {
            self.encoding_check = Some(EncodingCheck::Heuristic(decoded.encoding));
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
        if let Some(check) = &p.encoding_check {
            locator["encoding_check"] = match check {
                EncodingCheck::Heuristic(name) => {
                    json!({"verified":true, "method":"heuristic", "encoding":name})
                }
                EncodingCheck::Uncertain(names) => json!({"verified":false, "alternatives":names}),
            };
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
        let mut parts = docx::xml(xml_bytes, "/", false)?;
        for part in &mut parts {
            part.note_encoding(&decoded);
        }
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
    for part in &mut parts {
        part.note_encoding(&decoded);
    }
    text("txt", inventory, parts, emit)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepted_heuristic_decisions_are_visible_on_each_locator() -> Result<()> {
        for source in ["Я!", "<a>Привет</a>"] {
            let bytes = encoding_rs::WINDOWS_1251.encode(source).0;
            let probe = plain(&bytes, None)?;
            let check = &probe["sheets"][0]["encoding_check"];
            assert_eq!(check["method"], "heuristic");
            assert_eq!(check["encoding"], "windows-1251");
            assert_eq!(check["verified"], true);
        }
        let utf8 = plain("Я!".as_bytes(), None)?;
        assert!(utf8["sheets"][0].get("encoding_check").is_none());
        Ok(())
    }

    #[test]
    fn encoding_uncertain_never_emits_guessed_text() -> Result<()> {
        let mut mixed = "Привет, мир!".as_bytes().to_vec();
        mixed.push(0xe0);
        let mut damaged = "Привет, мир!".as_bytes().to_vec();
        damaged[5] = 0xff;
        let cases = [
            // Same score for Windows-1251 and IBM866.
            ("tie", vec![0xe0]),
            ("latin-1-separate", b"\xc0 la carte".to_vec()),
            ("latin-1-sparse", b"\xc0 partir de 10 euros".to_vec()),
            ("latin-1-symbols", b"\xa9 2000, \xa3 5".to_vec()),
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
