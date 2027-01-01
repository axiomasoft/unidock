//! Optional local derivative. The structural reader never owns a socket or sees the database.

mod layer;
mod response;
mod search;
mod validate;
mod wire;

use crate::*;
use anyhow::bail;
pub use layer::command;
#[cfg(feature = "lab")]
pub use layer::command_with;
use serde_json::json;
use std::time::Duration;
#[cfg(test)]
use validate::decode_with_outcome;
pub use wire::{GuardedSend, OcrTransport, UnixOcrTransport};

#[cfg(not(test))]
use unidock_core::ocr_plan::parse_max_ocr_pages;
pub use unidock_core::ocr_plan::{DEFAULT_MAX_OCR_PAGES, OcrPageOutcome, plan_ocr_layers};
#[cfg(test)]
pub use unidock_core::ocr_plan::{OcrProfile, parse_max_ocr_pages, validate_channel_path};

pub(super) const METHOD: &[u8] = include_bytes!("../../../../engines/ocr/method.lock");

pub const DEFAULT_DOC_BUDGET_S: u64 = 480;
const MIN_DOC_BUDGET_S: u64 = 30;
const MAX_DOC_BUDGET_S: u64 = 3600;

pub fn parse_doc_budget_s(raw: Option<&str>) -> Result<Duration> {
    let Some(raw) = raw else {
        return Ok(Duration::from_secs(DEFAULT_DOC_BUDGET_S));
    };
    let secs: u64 = raw
        .trim()
        .parse()
        .map_err(|_| anyhow::anyhow!(Error::Configuration))?;
    ensure!(
        (MIN_DOC_BUDGET_S..=MAX_DOC_BUDGET_S).contains(&secs),
        Error::Configuration
    );
    Ok(Duration::from_secs(secs))
}

fn read_doc_budget_from_env() -> Result<Duration> {
    match std::env::var("FS_OCR_DOC_BUDGET_S") {
        Ok(val) => parse_doc_budget_s(Some(&val)),
        Err(std::env::VarError::NotPresent) => parse_doc_budget_s(None),
        Err(_) => bail!(Error::Configuration),
    }
}

pub fn max_ocr_pages_with_policy(policy: OcrBuildPolicy) -> Result<usize> {
    if policy.enabled != Some(true) {
        return Ok(0);
    }
    match std::env::var("FS_OCR_MAX_PAGES") {
        Ok(val) => {
            Ok(parse_max_ocr_pages(Some(&val))?
                .min(policy.max_pages.unwrap_or(DEFAULT_MAX_OCR_PAGES)))
        }
        Err(std::env::VarError::NotPresent) => {
            Ok(policy.max_pages.unwrap_or(DEFAULT_MAX_OCR_PAGES))
        }
        Err(_) => bail!(Error::Configuration),
    }
}

#[cfg(test)]
fn layers(catalog: &Value, pages: &[Value]) -> Vec<Value> {
    layers_with_limit(catalog, pages, DEFAULT_MAX_OCR_PAGES)
}

pub fn layers_with_limit(catalog: &Value, pages: &[Value], max_pages: usize) -> Vec<Value> {
    plan_ocr_layers(catalog, pages, max_pages, &hash(METHOD))
}

#[cfg(test)]
mod tests {
    use super::validate::decode;
    use super::*;

    #[test]
    fn bind_and_confine() -> Result<()> {
        let req = json!({"page":1,"object":[1,0],"rotate":0,"sha":hash("source"),"method":hash("version")});
        let mut reply = json!({"request":req,"records":[{"kind":"region","crop":[],"unit":"1","engine":"test","weights":"test","object":[1,0],"rotate":0,"profiles":{"ocr":{}},"gaps":[],"row":9,"segment":0}]});
        let rows = decode(&serde_json::to_vec(&reply)?, &req)?;
        ensure!(rows[0]["row"] == 1 && rows[0]["segment"].is_null());
        ensure!(decode(&serde_json::to_vec(&reply)?, &json!({"page":2})).is_err());
        reply["records"]
            .as_array_mut()
            .unwrap()
            .push(json!({"kind":"line","profile":"ocr","words":[1]}));
        ensure!(decode(&serde_json::to_vec(&reply)?, &req).is_err());
        ensure!(layers(&json!({"format":"xlsx"}), &[json!({})]).is_empty());
        Ok(())
    }

    #[test]
    fn reject_invalid_records_and_cap_layers() -> Result<()> {
        let req = json!({"page":1,"object":[1,0],"rotate":0,"sha":hash("source"),"method":hash("version")});
        let empty = json!({"request":req,"records":[]});
        ensure!(decode(&serde_json::to_vec(&empty)?, &req).is_err());
        let bad_profile = json!({"request":req,"records":[
            {"kind":"region","crop":[],"unit":"1","engine":"test","weights":"test","object":[1,0],"rotate":0,"profiles":{"ocr":{}},"gaps":[]},
            {"kind":"word","px":[],"confidence":0.97,"profile":"unknown","text":"1","pdf_mpt":[[0,0],[1,0],[1,1],[0,1]]}
        ]});
        ensure!(decode(&serde_json::to_vec(&bad_profile)?, &req).is_err());
        let bad_coord = json!({"request":req,"records":[
            {"kind":"region","crop":[],"unit":"1","engine":"test","weights":"test","object":[1,0],"rotate":0,"profiles":{"ocr":{}},"gaps":[]},
            {"kind":"word","px":[],"confidence":0.97,"profile":"ocr","text":"1","pdf_mpt":[[2_000_000_000,0],[1,0],[1,1],[0,1]]}
        ]});
        ensure!(decode(&serde_json::to_vec(&bad_coord)?, &req).is_err());
        let pages: Vec<Value> = (1..=40)
            .map(|n| json!({"part":format!("part{n}")}))
            .collect();
        let out = layers(&json!({"format":"pdf"}), &pages);
        ensure!(out.len() == 32);
        ensure!(out[0]["part"] == "ocr1" && out[31]["part"] == "ocr32");
        let expected_method = hash(METHOD);
        ensure!(out.iter().all(|v| v["method"] == expected_method));
        Ok(())
    }

    #[test]
    fn ocr_profile_and_channel_validation() {
        assert_eq!(OcrProfile::parse("ocr"), Some(OcrProfile::Ocr));
        assert_eq!(OcrProfile::parse("prepared"), Some(OcrProfile::Prepared));
        assert_eq!(OcrProfile::parse("cell_block"), Some(OcrProfile::CellBlock));
        assert_eq!(OcrProfile::parse("cell_line"), Some(OcrProfile::CellLine));
        assert_eq!(OcrProfile::parse("local6"), None);
        assert_eq!(OcrProfile::parse("local7"), None);
        assert_eq!(OcrProfile::parse("unknown"), None);

        assert!(validate_channel_path("/run/unidock/ocr.sock").is_ok());
        assert!(validate_channel_path("").is_err());
        assert!(validate_channel_path("relative/ocr.sock").is_err());
        assert!(validate_channel_path("/run/../ocr.sock").is_err());
    }

    #[test]
    fn max_pages_limit_and_three_ocr_outcomes() -> Result<()> {
        assert_eq!(parse_max_ocr_pages(None)?, DEFAULT_MAX_OCR_PAGES);
        assert_eq!(parse_max_ocr_pages(Some("64"))?, 64);
        assert_eq!(parse_max_ocr_pages(Some("1024"))?, 1024);
        assert_eq!(parse_max_ocr_pages(Some("2048"))?, 2048);
        for bad in ["0", "100001", "abc", "-1"] {
            assert_eq!(
                Error::from_anyhow(&parse_max_ocr_pages(Some(bad)).unwrap_err()),
                Some(Error::Configuration)
            );
        }

        let pages: Vec<Value> = (1..=100)
            .map(|n| json!({"part":format!("part{n}")}))
            .collect();
        assert_eq!(
            layers_with_limit(&json!({"format":"pdf"}), &pages, 64).len(),
            64
        );
        assert_eq!(
            layers_with_limit(&json!({"format":"pdf"}), &pages, 5000).len(),
            100
        );

        let req = json!({"page":1,"object":[1,0],"rotate":0,"sha":hash("source"),"method":hash("version")});
        for (status, expected, reason) in [
            (None, OcrPageOutcome::Ok, "ocr_unverified"),
            (Some("OK"), OcrPageOutcome::Ok, "ocr_unverified"),
            (Some("NATIVE_ONLY"), OcrPageOutcome::Ok, "ocr_unverified"),
            (
                Some("EMPTY_RENDER"),
                OcrPageOutcome::EmptyRender,
                "empty_render",
            ),
            (
                Some("RENDER_FAILED"),
                OcrPageOutcome::RenderFailed,
                "render_failed",
            ),
            (Some("OCR_EMPTY"), OcrPageOutcome::OcrEmpty, "ocr_empty"),
        ] {
            let mut region = json!({"kind":"region","crop":[],"unit":"1","engine":"test","weights":"test","object":[1,0],"rotate":0,"profiles":{},"gaps":[]});
            if let Some(s) = status {
                region["status"] = json!(s);
            }
            let reply = json!({"request":req,"records":[region]});
            let (_, outcome) = decode_with_outcome(&serde_json::to_vec(&reply)?, &req)?;
            assert_eq!(outcome, expected);
            assert_eq!(outcome.reason(), reason);
        }
        let bad = json!({"request":req,"records":[{"kind":"region","status":"UNKNOWN","object":[1,0],"rotate":0,"profiles":{},"gaps":[]}]});
        assert_eq!(
            Error::from_anyhow(&decode_with_outcome(&serde_json::to_vec(&bad)?, &req).unwrap_err()),
            Some(Error::BadSchema)
        );
        let non_str = json!({"request":req,"records":[{"kind":"region","status":123,"object":[1,0],"rotate":0,"profiles":{},"gaps":[]}]});
        assert_eq!(
            Error::from_anyhow(
                &decode_with_outcome(&serde_json::to_vec(&non_str)?, &req).unwrap_err()
            ),
            Some(Error::BadSchema)
        );
        Ok(())
    }

    #[test]
    fn accepts_v2_seal_multi_table_secondary_and_resolution() -> Result<()> {
        let req = json!({"wire_version":2,"page":1,"object":[1,0],"rotate":0,"sha":hash("source"),"method":hash("version")});
        let pt = json!([[0, 0], [1000, 0], [1000, 500], [0, 500]]);
        let reply = json!({
            "request": req,
            "records": [
                {"kind":"region","crop":[],"unit":"1","engine":"test","weights":"test","object":[1,0],"rotate":0,"profiles":{"ocr":{},"prepared":{}},"gaps":[]},
                {"kind":"word","px":[],"confidence":0.97,"profile":"ocr","text":"10","pdf_mpt":pt},
                {"kind":"seal","pdf_mpt":pt,"chromatic_ratio":0.25,"confidence":0.91},
                {"kind":"table","inverse":["1","0","0","1","0","0"],"deskew_ccw":"0","row_groups":[],"products":[],"table_id":0,"x":[0,10],"y":[0,10]},
                {
                    "kind":"cell","box":[],"alternatives":[],"conflict":false,"table_id":0,"rows":[0,1],"columns":[0,1],"pdf_mpt":pt,
                    "readings":{"ocr":{"words":[2],"text":"10"}},
                    "secondary_readings":{"eslav":{"text":"10","confidence":0.98},"cell_symbol":{"text":"10"}},
                    "resolution":{"winner":"eslav","method":"verified_repair","resolved_conflict":true}
                },
                {"kind":"table","inverse":["1","0","0","1","0","0"],"deskew_ccw":"0","row_groups":[],"products":[],"table_id":1,"x":[0,10],"y":[20,30]},
                {"kind":"cell","box":[],"alternatives":[],"conflict":false,"table_id":1,"rows":[0,1],"columns":[0,1],"pdf_mpt":pt,"readings":{"ocr":{"words":[2],"text":"10"}}}
            ]
        });
        let (rows, outcome) = decode_with_outcome(&serde_json::to_vec(&reply)?, &req)?;
        assert_eq!(outcome, OcrPageOutcome::Ok);
        assert_eq!(rows.len(), 7);
        assert!(rows.iter().all(|row| row["v"] == 2));
        let mut legacy = reply.clone();
        legacy["request"]["wire_version"] = json!(1);
        assert!(decode_with_outcome(&serde_json::to_vec(&legacy)?, &legacy["request"]).is_err());
        assert!(decode_with_outcome(&serde_json::to_vec(&legacy)?, &req).is_err());
        assert_eq!(rows[2]["observation"]["kind"], "seal");
        assert_eq!(
            rows[4]["observation"]["secondary_readings"]["eslav"]["text"],
            "10"
        );
        assert_eq!(rows[4]["observation"]["resolution"]["winner"], "eslav");

        let bad_seal = json!({
            "request": req,
            "records": [
                {"kind":"region","crop":[],"unit":"1","engine":"test","weights":"test","object":[1,0],"rotate":0,"profiles":{},"gaps":[]},
                {"kind":"seal","pdf_mpt":pt,"chromatic_ratio":1.5,"confidence":0.9}
            ]
        });
        assert!(decode_with_outcome(&serde_json::to_vec(&bad_seal)?, &req).is_err());

        let bad_sec = json!({
            "request": req,
            "records": [
                {"kind":"region","crop":[],"unit":"1","engine":"test","weights":"test","object":[1,0],"rotate":0,"profiles":{"ocr":{}},"gaps":[]},
                {"kind":"word","px":[],"confidence":0.97,"profile":"ocr","text":"10","pdf_mpt":pt},
                {"kind":"cell","pdf_mpt":pt,"readings":{"ocr":{"words":[2],"text":"10"}},"secondary_readings":{"eslav":{"text":42}}}
            ]
        });
        assert!(decode_with_outcome(&serde_json::to_vec(&bad_sec)?, &req).is_err());
        Ok(())
    }

    #[test]
    fn doc_budget_parser_validates_bounds() {
        assert_eq!(
            parse_doc_budget_s(None).unwrap(),
            Duration::from_secs(DEFAULT_DOC_BUDGET_S)
        );
        assert_eq!(
            parse_doc_budget_s(Some("30")).unwrap(),
            Duration::from_secs(30)
        );
        assert_eq!(
            parse_doc_budget_s(Some("3600")).unwrap(),
            Duration::from_secs(3600)
        );
        for bad in ["0", "29", "3601", "xyz", "-5", ""] {
            assert_eq!(
                Error::from_anyhow(&parse_doc_budget_s(Some(bad)).unwrap_err()),
                Some(Error::Configuration),
                "{bad}"
            );
        }
    }
}
