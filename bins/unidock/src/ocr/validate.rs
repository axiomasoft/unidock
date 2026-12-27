//! OCR observation record validation, packetization, and strict identity binding.

use crate::*;
use anyhow::bail;
use unidock_core::ocr_plan::{OcrPageOutcome, OcrProfile, is_valid_observation_kind};

pub(super) const FRAME: usize = 1 << 20;
const MAX_OCR_ROWS: usize = 65_536;

pub(super) fn decode_with_outcome(
    buf: &[u8],
    request: &Value,
) -> Result<(Vec<Value>, OcrPageOutcome)> {
    let mut reply: Value = serde_json::from_slice(buf)?;
    ensure!(
        serde_json::to_vec(&reply)? == buf && reply["request"] == *request,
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
    let mut rows = vec![];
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
        // Never allow an engine to supply database keys, selectors, fragments or cells.
        rows.push(
            json!({"row":i+1,"cells":{},"strings":{},"v":1,"page":request["page"],
            "source_sha":request["sha"],"method":request["method"],"observation":data}),
        );
    }
    ensure!(!rows.is_empty(), "empty");
    Ok((rows, outcome))
}

#[cfg(test)]
pub(super) fn decode(buf: &[u8], request: &Value) -> Result<Vec<Value>> {
    decode_with_outcome(buf, request).map(|(rows, _)| rows)
}

pub(super) fn packets(rows: Vec<Value>) -> Result<Vec<Value>> {
    let mut result = vec![];
    for chunk in rows.chunks(128) {
        let value = json!({"v":1,"kind":"rows","cells":{},"strings":{},"records":chunk});
        ensure!(json_encoded_len(&value)? <= FRAME, Error::Limit);
        result.push(value);
    }
    Ok(result)
}
