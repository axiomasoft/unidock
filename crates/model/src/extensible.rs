//! Forward-compatible versioned JSON structures without `#[serde(flatten)]`,
//! RFC 8785 (JCS) + UTF-8 NFC canonicalization, and pure segment split helpers.
//! Strict D18 v1 wire contracts (`HostCommand`, `Address`, `HostRead`) stay unchanged.
use crate::{Error, sha};
use anyhow::{Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fmt::Write as _;
use unicode_normalization::UnicodeNormalization;

/// Preferred whitespace split window for archival segmented records.
pub const SEGMENT_WINDOW_MIN: usize = 380_000;
/// Maximum byte length of a single archival segment fragment before JSON escaping.
pub const SEGMENT_WINDOW_MAX: usize = 400_000;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExtensibleObservation {
    pub schema_v: u16,
    pub layer: String,
    pub state: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub canonical_decimal: Option<String>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub ext: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExtensibleMetadata {
    pub schema_v: u16,
    pub schema: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source: Option<String>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub ext: BTreeMap<String, Value>,
}

/// Normalize a UTF-8 string to Unicode Normalization Form C (NFC).
pub fn normalize_nfc(s: &str) -> String {
    s.nfc().collect()
}

/// Recursively normalize all object keys and string values to UTF-8 NFC.
pub fn normalize_value_nfc(value: &Value) -> Value {
    match value {
        Value::String(s) => Value::String(normalize_nfc(s)),
        Value::Array(items) => Value::Array(items.iter().map(normalize_value_nfc).collect()),
        Value::Object(map) => {
            let mut out = serde_json::Map::with_capacity(map.len());
            for (k, v) in map {
                out.insert(normalize_nfc(k), normalize_value_nfc(v));
            }
            Value::Object(out)
        }
        other => other.clone(),
    }
}

/// Returns true if `s` is an exact base-10 decimal string (no exponent, no whitespace).
pub fn is_canonical_decimal(s: &str) -> bool {
    if s.is_empty() {
        return false;
    }
    let body = s.strip_prefix('-').unwrap_or(s);
    if body.is_empty() {
        return false;
    }
    let (int_part, frac_part) = match body.split_once('.') {
        Some((i, f)) => {
            if f.is_empty() || !f.bytes().all(|b| b.is_ascii_digit()) {
                return false;
            }
            (i, Some(f))
        }
        None => (body, None),
    };
    if int_part.is_empty() || !int_part.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }
    if int_part.len() > 1 && int_part.starts_with('0') {
        return false;
    }
    // Disallow negative zero.
    if s.starts_with('-')
        && int_part == "0"
        && frac_part.is_none_or(|f| f.bytes().all(|b| b == b'0'))
    {
        return false;
    }
    true
}

fn write_jcs_string(out: &mut String, s: &str) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\u{0008}' => out.push_str("\\b"),
            '\u{000C}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

fn write_jcs_number(out: &mut String, n: &serde_json::Number) -> Result<()> {
    if let Some(i) = n.as_i64() {
        let _ = write!(out, "{i}");
        return Ok(());
    }
    if let Some(u) = n.as_u64() {
        let _ = write!(out, "{u}");
        return Ok(());
    }
    let f = n
        .as_f64()
        .ok_or_else(|| anyhow::anyhow!(Error::BadSchema))?;
    ensure!(f.is_finite(), Error::BadSchema);
    if f == 0.0 {
        out.push('0');
        return Ok(());
    }
    // Format finite IEEE-754 float canonically without trailing fractional zeroes.
    let s = serde_json::to_string(n)?;
    if let Some(stripped) = s.strip_suffix(".0") {
        out.push_str(stripped);
    } else if s == "-0" || s == "-0.0" {
        out.push('0');
    } else {
        out.push_str(&s);
    }
    Ok(())
}

fn write_jcs_value(out: &mut String, value: &Value) -> Result<()> {
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => write_jcs_number(out, n)?,
        Value::String(s) => write_jcs_string(out, s),
        Value::Array(items) => {
            out.push('[');
            for (idx, item) in items.iter().enumerate() {
                if idx > 0 {
                    out.push(',');
                }
                write_jcs_value(out, item)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            // RFC 8785 §3.2.3: sort property names by UTF-16 code-unit order.
            let mut entries: Vec<(Vec<u16>, &String, &Value)> = map
                .iter()
                .map(|(k, v)| (k.encode_utf16().collect(), k, v))
                .collect();
            entries.sort_by(|a, b| a.0.cmp(&b.0));
            for pair in entries.windows(2) {
                if pair[0].0 == pair[1].0 {
                    bail!(Error::BadSchema);
                }
            }
            out.push('{');
            for (idx, (_, k, v)) in entries.into_iter().enumerate() {
                if idx > 0 {
                    out.push(',');
                }
                write_jcs_string(out, k);
                out.push(':');
                write_jcs_value(out, v)?;
            }
            out.push('}');
        }
    }
    Ok(())
}

/// Canonicalize a JSON value using UTF-8 NFC normalization followed by RFC 8785 (JCS).
pub fn canonicalize_jcs(value: &Value) -> Result<String> {
    let nfc = normalize_value_nfc(value);
    let mut out = String::new();
    write_jcs_value(&mut out, &nfc)?;
    Ok(out)
}

/// Compute SHA-256 digest bytes of the RFC 8785 JCS + NFC canonical representation.
pub fn jcs_sha256(value: &Value) -> Result<Vec<u8>> {
    Ok(sha(canonicalize_jcs(value)?.as_bytes()))
}

/// Compute lowercase hex SHA-256 digest of the RFC 8785 JCS + NFC canonical representation.
pub fn jcs_hex(value: &Value) -> Result<String> {
    Ok(hex::encode(jcs_sha256(value)?))
}

/// Select a UTF-8 char-aligned split boundary for archival segmented records.
/// Prefers the last whitespace character in `[start + min_window, start + max_window]`,
/// falling back to `floor_char_boundary(start + max_window)`.
pub fn segment_split_point(raw: &str, start: usize, min_window: usize, max_window: usize) -> usize {
    if start >= raw.len() {
        return raw.len();
    }
    let hard_end = raw.floor_char_boundary(start.saturating_add(max_window).min(raw.len()));
    if hard_end == raw.len() {
        return raw.len();
    }
    let min_end = raw
        .ceil_char_boundary(start.saturating_add(min_window).min(hard_end))
        .min(hard_end);
    if min_end < hard_end
        && let Some(rel) = raw[min_end..hard_end]
            .char_indices()
            .rev()
            .find(|(_, ch)| ch.is_whitespace())
            .map(|(off, ch)| off + ch.len_utf8())
    {
        let cand = min_end + rel;
        if cand > start && cand <= hard_end && raw.is_char_boundary(cand) {
            return cand;
        }
    }
    if hard_end > start {
        hard_end
    } else {
        raw.ceil_char_boundary(start + 1).min(raw.len())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn versioned_ext_round_trip_and_rejects_unknown_fields() {
        let input = json!({
            "schema_v": 2,
            "layer": "ocr_tesseract",
            "state": "present",
            "text": "600,00",
            "canonical_decimal": "600.00",
            "ext": {
                "future_confidence_vector": [0.91, 0.99],
                "future_role": "cell"
            }
        });
        let parsed: ExtensibleObservation = serde_json::from_value(input.clone()).unwrap();
        assert_eq!(parsed.schema_v, 2);
        assert_eq!(parsed.ext.len(), 2);
        assert_eq!(serde_json::to_value(parsed).unwrap(), input);

        // Unknown top-level field MUST be rejected (no #[serde(flatten)]).
        let bad = json!({
            "schema_v": 2,
            "layer": "ocr_tesseract",
            "state": "present",
            "unregistered_top_level": true
        });
        assert!(serde_json::from_value::<ExtensibleObservation>(bad).is_err());

        let meta_input = json!({
            "schema_v": 1,
            "schema": "reference-snapshot/1",
            "source": "agy",
            "ext": {
                "cohort": "validation",
                "custom_tag": "x"
            }
        });
        let meta: ExtensibleMetadata = serde_json::from_value(meta_input.clone()).unwrap();
        assert_eq!(meta.ext["cohort"], json!("validation"));
        assert_eq!(serde_json::to_value(meta).unwrap(), meta_input);
    }

    #[test]
    fn canonical_jcs_normalizes_nfc_sorts_utf16_and_handles_negative_zero() {
        // Decomposed Cyrillic 'й' = 'и' + U+0306 vs precomposed U+0439.
        // U+FF21 (fullwidth 'A') is NFC-stable and > surrogate 0xD83D in UTF-16 order.
        let nfd_obj = json!({
            "b": "и\u{0306}",
            "a": -0.0,
            "\u{ff21}": "fullwidth",
            "\u{1f600}": "emoji"
        });
        let nfc_obj = json!({
            "a": 0,
            "b": "й",
            "\u{1f600}": "emoji",
            "\u{ff21}": "fullwidth"
        });
        let j1 = canonicalize_jcs(&nfd_obj).unwrap();
        let j2 = canonicalize_jcs(&nfc_obj).unwrap();
        assert_eq!(j1, j2);
        assert_eq!(jcs_hex(&nfd_obj).unwrap(), jcs_hex(&nfc_obj).unwrap());
        // In UTF-16 code units: U+1F600 (0xD83D 0xDE00) < U+FF21 (0xFF21).
        let emoji_pos = j1.find("\"\u{1f600}\"").unwrap();
        let fullwidth_pos = j1.find("\"\u{ff21}\"").unwrap();
        assert!(
            emoji_pos < fullwidth_pos,
            "expected UTF-16 sort order: {j1}"
        );
    }

    #[test]
    fn validates_canonical_decimal_strings() {
        for ok in ["0", "0.0", "1", "1200.50", "-42.001"] {
            assert!(is_canonical_decimal(ok), "expected valid: {ok}");
        }
        for bad in ["", "-", "01", "-0", "-0.00", "1.", ".5", "1e3", "1,5", " 1"] {
            assert!(!is_canonical_decimal(bad), "expected invalid: {bad}");
        }
    }

    #[test]
    fn segment_split_prefers_whitespace_window_and_utf8_boundary() {
        let mut s = "а".repeat(385);
        s.push(' ');
        s.push_str(&"б".repeat(50));
        let start = 0;
        let split = segment_split_point(&s, start, 380, 800);
        assert!(s.is_char_boundary(split));
        assert!(s[..split].ends_with(' '));
        assert!(split > 380 && split <= 800);
    }
}
