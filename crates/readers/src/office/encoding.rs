//! Deterministic text encoding detection on top of `encoding_rs`.
//! Supports UTF-8 (with/without BOM), UTF-16LE/BE (with/without BOM),
//! and Russian 8-bit encodings (Windows-1251, CP866/IBM866, KOI8-R).

use anyhow::{Result, bail, ensure};
use fasynthes_model::Error;

pub(super) struct DecodedText {
    pub encoding: &'static str,
    pub text: String,
    pub is_utf8_exact: bool,
}

fn has_forbidden_control(s: &str) -> bool {
    s.chars().any(|c| c.is_control() && !c.is_whitespace())
}

fn has_raw_binary_control(input: &[u8]) -> bool {
    input.iter().any(|&b| {
        b == 0 || b == 0x7f || (b < 0x20 && !matches!(b, b'\t' | b'\n' | b'\r' | 0x0b | 0x0c))
    })
}

fn decode_utf16_bytes(bytes: &[u8], be: bool) -> Option<String> {
    if !bytes.len().is_multiple_of(2) {
        return None;
    }
    let units: Vec<u16> = bytes
        .as_chunks::<2>()
        .0
        .iter()
        .map(|&pair| {
            if be {
                u16::from_be_bytes(pair)
            } else {
                u16::from_le_bytes(pair)
            }
        })
        .collect();
    let text = String::from_utf16(&units).ok()?;
    if text.is_empty() || has_forbidden_control(&text) {
        return None;
    }
    Some(text)
}

fn detect_utf16_no_bom(input: &[u8]) -> Option<(&'static str, String)> {
    if input.len() < 4 || !input.len().is_multiple_of(2) {
        return None;
    }
    let pairs = input.as_chunks::<2>().0;
    let total = pairs.len();
    let le_hits = pairs
        .iter()
        .filter(|&&[lo, hi]| (hi == 0x00 && lo != 0x00) || hi == 0x04)
        .count();
    let be_hits = pairs
        .iter()
        .filter(|&&[hi, lo]| (hi == 0x00 && lo != 0x00) || hi == 0x04)
        .count();
    let threshold = (total * 7) / 10;
    let (enc, be) = if le_hits >= threshold && le_hits > be_hits {
        ("UTF-16LE", false)
    } else if be_hits >= threshold && be_hits > le_hits {
        ("UTF-16BE", true)
    } else {
        return None;
    };
    let text = decode_utf16_bytes(input, be)?;
    let printable = text
        .chars()
        .filter(|c| c.is_alphanumeric() || c.is_whitespace() || c.is_ascii_punctuation())
        .count();
    if printable * 10 < text.chars().count() * 8 {
        return None;
    }
    Some((enc, text))
}

fn is_cyrillic_lower(c: char) -> bool {
    matches!(c, 'а'..='я' | 'ё')
}

fn is_cyrillic_upper(c: char) -> bool {
    matches!(c, 'А'..='Я' | 'Ё')
}

fn is_cyrillic(c: char) -> bool {
    is_cyrillic_lower(c) || is_cyrillic_upper(c)
}

fn letter_weight(c: char) -> i64 {
    match c {
        'о' | 'е' | 'а' | 'и' | 'н' | 'т' | 'с' | 'р' => 12,
        'в' | 'л' | 'к' | 'м' | 'д' | 'п' | 'у' | 'я' => 9,
        'ы' | 'ь' | 'г' | 'з' | 'б' | 'ч' | 'й' | 'х' => 6,
        'ж' | 'ш' | 'ю' | 'ц' | 'щ' | 'э' | 'ф' | 'ъ' | 'ё' => 3,
        'А' | 'В' | 'Д' | 'Е' | 'И' | 'К' | 'М' | 'Н' | 'О' | 'П' | 'Р' | 'С' | 'Т' | 'Я' => {
            4
        }
        'Ъ' | 'Ы' | 'Ь' | 'Щ' | 'Ф' | 'Э' | 'Ё' => 1,
        'А'..='Я' => 3,
        _ => 0,
    }
}

const COMMON_BIGRAMS: &[&str] = &[
    "ст", "но", "то", "на", "ен", "ни", "ра", "ко", "ро", "ов", "по", "пр", "ре", "ос", "го", "ер",
    "ор", "во", "не", "ал", "ин", "ри", "ли", "ка", "та", "ти", "ла", "те", "де", "ел", "ол", "ан",
    "ар", "да", "ле", "ме", "ми", "мо", "об", "од", "от", "па", "пе", "ру", "ск", "со", "тр", "уп",
    "см", "ет", "ве", "за", "из", "ия", "ке", "ки", "ль", "ма", "нь", "ок", "он", "оп", "се", "си",
    "сс", "сь", "ть", "ул", "ум", "ур", "че", "щи", "ые", "ый", "ьн",
];

fn score_cyrillic(text: &str) -> i64 {
    let mut score: i64 = 0;
    let mut prev: Option<char> = None;
    let mut prev2: Option<char> = None;
    let mut lower_buf = String::with_capacity(8);

    for ch in text.chars() {
        if is_cyrillic_lower(ch) || is_cyrillic_upper(ch) {
            score += letter_weight(ch);
        } else if ('\u{2500}'..='\u{259f}').contains(&ch) {
            // Box-drawing and block characters strongly indicate CP1251/KOI8-R misread as CP866.
            score -= 60;
        } else if matches!(ch, '«' | '»' | '№' | '—' | '–') {
            score += 6;
        } else if ch.is_ascii() {
            // Neutral ASCII bytes do not differentiate single-byte Cyrillic encodings.
        } else if ('\u{00a0}'..='\u{024f}').contains(&ch) {
            // Latin-1 / Extended symbols where Cyrillic is expected.
            score -= 20;
        } else if !ch.is_whitespace() && !ch.is_alphanumeric() {
            score -= 10;
        }

        if let Some(p) = prev {
            // Mixed case transition (lower -> upper) inside a word is the primary
            // discriminator between Windows-1251 and KOI8-R.
            if is_cyrillic_lower(p) && is_cyrillic_upper(ch) {
                score -= 35;
            }
            if is_cyrillic_upper(p) && is_cyrillic_lower(ch) && prev2.is_some_and(is_cyrillic_lower)
            {
                score -= 25;
            }
            if is_cyrillic(p) && is_cyrillic(ch) {
                lower_buf.clear();
                for lc in p.to_lowercase() {
                    lower_buf.push(lc);
                }
                for lc in ch.to_lowercase() {
                    lower_buf.push(lc);
                }
                if COMMON_BIGRAMS.contains(&lower_buf.as_str()) {
                    score += 20;
                }
            }
        }
        prev2 = prev;
        prev = Some(ch);
    }
    score
}

pub(super) fn decode_text(input: &[u8]) -> Result<DecodedText> {
    ensure!(!input.is_empty(), Error::Unsupported);

    // 1. Explicit BOM detection.
    if let Some(rest) = input.strip_prefix(b"\xef\xbb\xbf") {
        let s = std::str::from_utf8(rest).map_err(|_| anyhow::anyhow!(Error::Unsupported))?;
        ensure!(!has_forbidden_control(s), Error::Unsupported);
        // Preserve full UTF-8 string (including BOM) for exact offset accounting.
        let full = std::str::from_utf8(input).map_err(|_| anyhow::anyhow!(Error::Unsupported))?;
        return Ok(DecodedText {
            encoding: "UTF-8",
            text: full.to_owned(),
            is_utf8_exact: true,
        });
    }
    if let Some(rest) = input.strip_prefix(b"\xff\xfe") {
        let text =
            decode_utf16_bytes(rest, false).ok_or_else(|| anyhow::anyhow!(Error::Unsupported))?;
        return Ok(DecodedText {
            encoding: "UTF-16LE",
            text,
            is_utf8_exact: false,
        });
    }
    if let Some(rest) = input.strip_prefix(b"\xfe\xff") {
        let text =
            decode_utf16_bytes(rest, true).ok_or_else(|| anyhow::anyhow!(Error::Unsupported))?;
        return Ok(DecodedText {
            encoding: "UTF-16BE",
            text,
            is_utf8_exact: false,
        });
    }

    // 2. Strict UTF-8 without BOM (only if it has no forbidden control bytes such as UTF-16 NULs).
    if let Ok(s) = std::str::from_utf8(input) {
        if !has_forbidden_control(s) {
            return Ok(DecodedText {
                encoding: "UTF-8",
                text: s.to_owned(),
                is_utf8_exact: true,
            });
        }
        if let Some((encoding, text)) = detect_utf16_no_bom(input) {
            return Ok(DecodedText {
                encoding,
                text,
                is_utf8_exact: false,
            });
        }
        bail!(Error::Unsupported);
    }

    // 3. Heuristic UTF-16LE / UTF-16BE without BOM.
    if let Some((encoding, text)) = detect_utf16_no_bom(input) {
        return Ok(DecodedText {
            encoding,
            text,
            is_utf8_exact: false,
        });
    }

    // 4. Reject binary inputs before attempting single-byte legacy encodings.
    ensure!(!has_raw_binary_control(input), Error::Unsupported);

    // 5. Score Russian single-byte encodings (Windows-1251, CP866, KOI8-R).
    let candidates = [
        ("windows-1251", encoding_rs::WINDOWS_1251),
        ("IBM866", encoding_rs::IBM866),
        ("KOI8-R", encoding_rs::KOI8_R),
    ];
    let mut best: Option<(i64, &'static str, String)> = None;
    for (name, enc) in candidates {
        let (decoded, had_errors) = enc.decode_without_bom_handling(input);
        if had_errors || has_forbidden_control(&decoded) {
            continue;
        }
        let sc = score_cyrillic(&decoded);
        if best.as_ref().is_none_or(|(b, _, _)| sc > *b) {
            best = Some((sc, name, decoded.into_owned()));
        }
    }
    match best {
        Some((sc, encoding, text)) if sc > 0 => Ok(DecodedText {
            encoding,
            text,
            is_utf8_exact: false,
        }),
        _ => bail!(Error::Unsupported),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE: &str = "Сметная стоимость строительно-монтажных работ составляет 12500,50 руб. Итого по разделу: 15000,00 руб.";

    #[test]
    fn detects_utf8_and_bom() -> Result<()> {
        let d = decode_text("Привет, мир!\n".as_bytes())?;
        assert_eq!(d.encoding, "UTF-8");
        assert!(d.is_utf8_exact);
        assert_eq!(d.text, "Привет, мир!\n");

        let mut bom = b"\xef\xbb\xbf".to_vec();
        bom.extend_from_slice(SAMPLE.as_bytes());
        let d = decode_text(&bom)?;
        assert_eq!(d.encoding, "UTF-8");
        assert!(d.is_utf8_exact);
        assert_eq!(d.text.trim_start_matches('\u{feff}'), SAMPLE);
        Ok(())
    }

    #[test]
    fn detects_utf16_le_and_be_with_and_without_bom() -> Result<()> {
        let le: Vec<u8> = SAMPLE.encode_utf16().flat_map(u16::to_le_bytes).collect();
        let be: Vec<u8> = SAMPLE.encode_utf16().flat_map(u16::to_be_bytes).collect();

        let mut le_bom = b"\xff\xfe".to_vec();
        le_bom.extend_from_slice(&le);
        let d = decode_text(&le_bom)?;
        assert_eq!(d.encoding, "UTF-16LE");
        assert_eq!(d.text, SAMPLE);

        let mut be_bom = b"\xfe\xff".to_vec();
        be_bom.extend_from_slice(&be);
        let d = decode_text(&be_bom)?;
        assert_eq!(d.encoding, "UTF-16BE");
        assert_eq!(d.text, SAMPLE);

        let d = decode_text(&le)?;
        assert_eq!(d.encoding, "UTF-16LE");
        assert_eq!(d.text, SAMPLE);

        let d = decode_text(&be)?;
        assert_eq!(d.encoding, "UTF-16BE");
        assert_eq!(d.text, SAMPLE);
        Ok(())
    }

    #[test]
    fn detects_cp1251_cp866_koi8r() -> Result<()> {
        for (name, enc) in [
            ("windows-1251", encoding_rs::WINDOWS_1251),
            ("IBM866", encoding_rs::IBM866),
            ("KOI8-R", encoding_rs::KOI8_R),
        ] {
            let (raw, _, unmappable) = enc.encode(SAMPLE);
            assert!(!unmappable, "{name}");
            let d = decode_text(&raw)?;
            assert_eq!(d.encoding, name);
            assert!(!d.is_utf8_exact);
            assert_eq!(d.text, SAMPLE);
        }
        // Short Russian strings must also resolve cleanly in Windows-1251 and CP866.
        for short in ["Я!", "Смета", "Итого: 100,50 руб."] {
            let (cp1251, _, _) = encoding_rs::WINDOWS_1251.encode(short);
            let d = decode_text(&cp1251)?;
            assert_eq!(d.encoding, "windows-1251", "{short}");
            assert_eq!(d.text, short);
        }
        let xml_cp1251 = r#"<?xml version="1.0" encoding="windows-1251"?><LocalEstimate><Meta><SchemaVersion>3.01</SchemaVersion><Name>Смета 1</Name></Meta></LocalEstimate>"#;
        let (raw_xml, _, _) = encoding_rs::WINDOWS_1251.encode(xml_cp1251);
        let decoded = decode_text(&raw_xml)?;
        assert_eq!(decoded.encoding, "windows-1251");
        assert!(decoded.text.contains("Смета 1"));
        Ok(())
    }

    #[test]
    fn rejects_empty_and_binary_inputs() {
        for bad in [
            b"".as_slice(),
            b"\x00\x01".as_slice(),
            b"\x00\x01\x02\x03".as_slice(),
            b"abc\x07def".as_slice(),
            b"\xff\xfe\x01".as_slice(),
        ] {
            assert!(decode_text(bad).is_err(), "{bad:?}");
        }
    }
}
