//! OCR observation record validation, projection, and strict identity binding.

use crate::*;
use anyhow::bail;
use serde_json::json;
use unidock_core::ocr_plan::{OcrPageOutcome, OcrProfile, is_valid_observation_kind};

pub(super) const FRAME: usize = 1 << 20;
const MAX_OCR_ROWS: usize = 65_536;

pub(super) fn validate_complete(buf: &[u8], request: &Value) -> Result<(Value, OcrPageOutcome)> {
    let mut reply = serde_json::from_slice::<super::response::Response>(buf)?.0;
    ensure!(
        reply.as_object().is_some_and(|v| v.len() == 2) && reply["request"] == *request,
        Error::Corrupt
    );
    let values = reply["records"].take();
    let region = &values[0];
    ensure!(
        region["object"] == request["object"]
            && region["object"].is_array()
            && region["rotate"] == request["rotate"]
            && region["profiles"].is_object()
            && region["gaps"].is_array(),
        "identity"
    );
    let outcome = OcrPageOutcome::from_status(region["status"].as_str())?;
    if region.get("status").is_some() && !region["status"].is_string() {
        bail!(Error::BadSchema);
    }
    let references = |words: &Value, profile: &str, before: usize| -> Result<()> {
        let ids = words.as_array().context("words")?;
        ensure!(!ids.is_empty(), "words");
        for id in ids {
            let n = id.as_u64().context("word")? as usize;
            ensure!(
                n > 0
                    && n <= before
                    && values[n - 1]["kind"] == "word"
                    && values[n - 1]["profile"] == profile,
                "reference"
            );
        }
        Ok(())
    };
    for (i, data) in values.as_array().context("records")?.iter().enumerate() {
        let kind = data["kind"].as_str().context("kind")?;
        ensure!(
            i < MAX_OCR_ROWS && json_encoded_len(data)? <= 262_144,
            Error::Limit
        );
        ensure!(
            if i == 0 {
                kind == "region"
            } else {
                is_valid_observation_kind(kind)
            },
            "kind"
        );
        if kind == "word" || kind == "line" {
            let profile = data["profile"].as_str().context("profile")?;
            ensure!(
                OcrProfile::parse(profile).is_some() && region["profiles"][profile].is_object(),
                "profile"
            );
            if kind == "line" {
                references(&data["words"], profile, i)?;
            } else {
                ensure!(data["text"].is_string(), "text");
            }
        }
        if kind == "cell" {
            for (profile, reading) in data["readings"].as_object().context("readings")? {
                references(&reading["words"], profile, i)?;
            }
            if let Some(sec) = data.get("secondary_readings") {
                let sec_obj = sec.as_object().context("secondary_readings")?;
                for (_name, reading) in sec_obj {
                    ensure!(
                        reading.is_object() && reading["text"].is_string(),
                        "secondary_readings"
                    );
                }
            }
            if let Some(res) = data.get("resolution") {
                let res_obj = res.as_object().context("resolution")?;
                if let Some(winner) = res_obj.get("winner") {
                    ensure!(winner.is_null() || winner.is_string(), "resolution");
                }
                if let Some(method) = res_obj.get("method") {
                    ensure!(method.is_string(), "resolution");
                }
            }
        }
        validate_geometry(kind, data)?;
    }
    Ok((values, outcome))
}

fn validate_geometry(kind: &str, data: &Value) -> Result<()> {
    if kind == "seal" {
        for field in ["chromatic_ratio", "confidence"] {
            let val = data[field].as_f64().context(field)?;
            ensure!(val.is_finite() && (0.0..=1.0).contains(&val), field);
        }
    }
    if kind == "word" || kind == "cell" || kind == "seal" {
        let points = data["pdf_mpt"].as_array().context("coordinates")?;
        ensure!(
            points.len() == 4
                && points
                    .iter()
                    .all(|p| p.as_array().is_some_and(|v| v.len() == 2
                        && v.iter().all(|n| n
                            .as_i64()
                            .is_some_and(|x| x.unsigned_abs() <= 1_000_000_000)))),
            "coordinates"
        );
    }
    Ok(())
}

// Projection only runs on a complete, verified, committed page, never on a wire prefix.
pub(super) fn decode_with_outcome(
    buf: &[u8],
    request: &Value,
) -> Result<(Vec<Value>, OcrPageOutcome)> {
    let (mut values, outcome) = validate_complete(buf, request)?;
    let mut rows = Vec::new();
    for (i, data) in values
        .as_array_mut()
        .context(Error::Corrupt)?
        .iter_mut()
        .enumerate()
    {
        let mut row = json!({"row":i+1,"cells":{},"strings":{},"v":1,"page":request["page"],
            "source_sha":request["sha"],"method":request["method"]});
        row["observation"] = data.take();
        rows.push(row);
    }
    Ok((rows, outcome))
}

#[cfg(test)]
pub(super) fn decode(buf: &[u8], request: &Value) -> Result<Vec<Value>> {
    decode_with_outcome(buf, request).map(|(rows, _)| rows)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accept_python_escaped_observations_and_reject_duplicate_keys() -> Result<()> {
        let request = json!({"object":[4,0],"rotate":0});
        let wire=br#"{"records":[{"gaps":[],"kind":"region","object":[4,0],"profiles":{"ocr":{}},"rotate":0},{"kind":"word","pdf_mpt":[[0,0],[1,0],[1,1],[0,1]],"profile":"ocr","text":"\u044f"}],"request":{"object":[4,0],"rotate":0}}"#;
        let (values, _) = validate_complete(wire, &request)?;
        assert_eq!(values[1]["text"], "я");
        let duplicated =
            String::from_utf8(wire.to_vec())?.replace("\"text\":", r#""text":"x","te\u0078t":"#);
        assert!(validate_complete(duplicated.as_bytes(), &request).is_err());
        Ok(())
    }
}
