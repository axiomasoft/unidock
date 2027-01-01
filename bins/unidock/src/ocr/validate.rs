//! OCR observation record validation, projection, and strict identity binding.

use crate::*;
use anyhow::bail;
use serde_json::json;
use unidock_core::ocr_plan::{OcrPageOutcome, OcrProfile, is_valid_observation_kind};

pub(super) const FRAME: usize = 1 << 20;
const MAX_OCR_ROWS: usize = 65_536;

fn schema(version: u64) -> Result<&'static jsonschema::Validator> {
    use std::sync::OnceLock;
    static V1: OnceLock<jsonschema::Validator> = OnceLock::new();
    static V2: OnceLock<jsonschema::Validator> = OnceLock::new();
    let (slot, source) = match version {
        1 => (
            &V1,
            include_str!("../../../../schemas/ocr/v1/observation.json"),
        ),
        2 => (
            &V2,
            include_str!("../../../../schemas/ocr/v2/observation.json"),
        ),
        _ => bail!(Error::BadSchema),
    };
    Ok(slot.get_or_init(|| {
        let schema: Value = serde_json::from_str(source).expect("pinned OCR schema");
        jsonschema::validator_for(&schema).expect("OCR validator")
    }))
}

pub(super) struct Verified {
    records: Value,
    version: u64,
}

fn row(request: &Value, version: u64, index: usize, data: Value) -> Value {
    let mut row = json!({"row":index+1,"cells":{},"strings":{},"v":version,"page":request["page"],
                       "source_sha":request["sha"],"method":request["method"]});
    row["observation"] = data;
    row
}

pub(super) fn validate_complete(buf: &[u8], request: &Value) -> Result<(Verified, OcrPageOutcome)> {
    let mut reply = serde_json::from_slice::<super::response::Response>(buf)?.0;
    let mut expected = request.clone();
    // Only historical reads may select a stored wire version. A fresh request
    // always supplies the expected version and must be echoed exactly.
    if expected.get("wire_version").is_none() {
        let saved = &reply["request"];
        if let Some(v) = saved.get("wire_version") {
            expected["wire_version"] = v.clone();
        }
        // Earlier methods sent none of the structural warnings. Accept that
        // exact old envelope only for projection. Search consults the page itself.
        let keys = [
            "operator_gap",
            "jbig2_lossy_substitution_risk",
            "page_metadata_incomplete",
        ];
        if keys.iter().all(|key| saved.get(key).is_none()) {
            let obj = expected.as_object_mut().context(Error::BadSchema)?;
            for key in keys {
                obj.remove(key);
            }
        }
    }
    ensure!(
        reply.as_object().is_some_and(|v| v.len() == 2) && reply["request"] == expected,
        Error::Corrupt
    );
    let version = match expected.get("wire_version") {
        Some(v) => v.as_u64().context(Error::BadSchema)?,
        None => 1,
    };
    let schema = schema(version)?;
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
    validate_records(&values)?;
    // Validate a single disposable envelope at a time. Never materialize
    // or store a packet prefix before the complete answer is committed.
    for (i, data) in values
        .as_array()
        .context(Error::Corrupt)?
        .iter()
        .enumerate()
    {
        ensure!(
            schema.is_valid(&row(request, version, i, data.clone())),
            Error::BadSchema
        );
    }
    Ok((
        Verified {
            records: values,
            version,
        },
        outcome,
    ))
}

fn validate_records(values: &Value) -> Result<()> {
    let region = &values[0];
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
    Ok(())
}

fn validate_geometry(kind: &str, data: &Value) -> Result<()> {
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
    let (mut verified, outcome) = validate_complete(buf, request)?;
    let mut rows = Vec::new();
    for (i, data) in verified
        .records
        .as_array_mut()
        .context(Error::Corrupt)?
        .iter_mut()
        .enumerate()
    {
        rows.push(row(request, verified.version, i, data.take()));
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

    fn sample() -> (Value, Value) {
        let request = json!({"wire_version":2,"page":1,"sha":hash("pdf"),"method":hash("method"),"object":[4,0],"rotate":0});
        let reply = json!({"request":request,"records":[
            {"kind":"region","object":[4,0],"rotate":0,"profiles":{"ocr":{}},"gaps":[],"engine":"test","weights":"test","crop":[],"unit":"1"},
            {"kind":"word","profile":"ocr","text":"я","px":[],"confidence":0.95,"pdf_mpt":[[0,0],[1,0],[1,1],[0,1]]}
        ]});
        (request, reply)
    }

    #[test]
    fn page_warnings_echoed_on_send_and_optional_only_on_historical_reads() -> Result<()> {
        let (mut req, mut reply) = sample();
        let original = reply.to_string();
        req["operator_gap"] = json!("limit");
        req["jbig2_lossy_substitution_risk"] = json!(true);
        req["page_metadata_incomplete"] = json!(true);
        assert!(validate_complete(original.as_bytes(), &req).is_err());
        reply["request"] = req.clone();
        validate_complete(reply.to_string().as_bytes(), &req)?;
        req.as_object_mut().unwrap().remove("wire_version");
        decode_with_outcome(original.as_bytes(), &req)?;
        decode_with_outcome(reply.to_string().as_bytes(), &req)?;
        reply["request"]["operator_gap"] = json!("changed");
        assert!(decode_with_outcome(reply.to_string().as_bytes(), &req).is_err());
        reply["request"]
            .as_object_mut()
            .unwrap()
            .remove("operator_gap");
        assert!(decode_with_outcome(reply.to_string().as_bytes(), &req).is_err());
        Ok(())
    }

    #[test]
    fn accept_python_escaped_observations_and_reject_duplicate_keys() -> Result<()> {
        let (request, reply) = sample();
        let wire = reply.to_string().replace("я", r"\u044f");
        let (values, _) = decode_with_outcome(wire.as_bytes(), &request)?;
        assert_eq!(values[1]["observation"]["text"], "я");
        let duplicated = wire.replace("\"text\":", r#""text":"x","te\u0078t":"#);
        assert!(validate_complete(duplicated.as_bytes(), &request).is_err());
        Ok(())
    }

    #[test]
    fn missing_required_wire_fields_block_publication() {
        for field in ["confidence", "px"] {
            let (request, mut reply) = sample();
            reply["records"][1].as_object_mut().unwrap().remove(field);
            assert!(validate_complete(reply.to_string().as_bytes(), &request).is_err());
        }
    }

    #[test]
    fn reject_out_of_range_fractions_before_json_rounding() {
        let (request, reply) = sample();
        let wire = reply.to_string();
        for bad in ["1.0000000000000001", "-1e-500", "10000000000000001e-16"] {
            assert!(validate_complete(wire.replace("0.95", bad).as_bytes(), &request).is_err());
        }
        for good in ["0", "0.1", "1.0000", "1e-6", "10e-1", "0.01e+2"] {
            assert!(validate_complete(wire.replace("0.95", good).as_bytes(), &request).is_ok());
        }
    }
}
