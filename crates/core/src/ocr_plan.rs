//! Pure OCR layer planning, page outcomes, limits, and socket path validation.
use anyhow::{Result, bail, ensure};
use serde_json::{Value, json};
use std::path::{Component, Path, PathBuf};
use unidock_model::Error;

pub const DEFAULT_MAX_OCR_PAGES: usize = 32;
pub const HARD_MAX_OCR_PAGES: usize = 100_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OcrPageOutcome {
    Ok,
    EmptyRender,
    RenderFailed,
    OcrEmpty,
    Unavailable,
    Budget,
}

impl OcrPageOutcome {
    pub const fn reason(self) -> &'static str {
        match self {
            Self::Ok => "ocr_unverified",
            Self::EmptyRender => "empty_render",
            Self::RenderFailed => "render_failed",
            Self::OcrEmpty => "ocr_empty",
            Self::Unavailable => "ocr_unavailable",
            Self::Budget => "ocr_budget",
        }
    }

    pub fn from_status(status: Option<&str>) -> Result<Self> {
        match status {
            None | Some("OK") | Some("NATIVE_ONLY") => Ok(Self::Ok),
            Some("EMPTY_RENDER") => Ok(Self::EmptyRender),
            Some("RENDER_FAILED") => Ok(Self::RenderFailed),
            Some("OCR_EMPTY") => Ok(Self::OcrEmpty),
            Some(_) => bail!(Error::BadSchema),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OcrProfile {
    Ocr,
    Prepared,
    CellBlock,
    CellLine,
}

impl OcrProfile {
    pub fn parse(raw: &str) -> Option<Self> {
        match raw {
            "ocr" => Some(Self::Ocr),
            "prepared" => Some(Self::Prepared),
            "cell_block" => Some(Self::CellBlock),
            "cell_line" => Some(Self::CellLine),
            _ => None,
        }
    }
}

pub fn is_valid_observation_kind(kind: &str) -> bool {
    matches!(
        kind,
        "word" | "line" | "table" | "cell" | "native" | "placement" | "seal"
    )
}

pub fn parse_max_ocr_pages(raw: Option<&str>) -> Result<usize> {
    let Some(raw) = raw else {
        return Ok(DEFAULT_MAX_OCR_PAGES);
    };
    let parsed: usize = raw
        .parse()
        .map_err(|_| anyhow::anyhow!(Error::Configuration))?;
    ensure!(
        (1..=HARD_MAX_OCR_PAGES).contains(&parsed),
        Error::Configuration
    );
    Ok(parsed)
}

pub fn validate_channel_path(raw: &str) -> Result<PathBuf> {
    ensure!(!raw.is_empty() && raw.len() <= 256, Error::Configuration);
    let path = Path::new(raw);
    ensure!(
        path.is_absolute() && !path.components().any(|c| matches!(c, Component::ParentDir)),
        Error::Configuration
    );
    Ok(path.to_path_buf())
}

pub fn plan_ocr_layers(
    catalog: &Value,
    pages: &[Value],
    max_pages: usize,
    method_hash: &str,
) -> Vec<Value> {
    if catalog["format"] != "pdf" {
        return vec![];
    }
    let cap = max_pages.min(HARD_MAX_OCR_PAGES);
    (1..=pages.len().min(cap))
        .map(|n| {
            json!({
                "part": format!("ocr{n}"),
                "name": "ocr/1",
                "format": "pdf",
                "page": n,
                "base": pages[n - 1]["part"],
                "method": method_hash,
                "ordinal": pages.len() + n - 1,
                "path": format!("/pages/{n}/ocr/1")
            })
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plans_pdf_layers_within_limit_and_skips_non_pdf() {
        let pages = vec![
            json!({"part": "page1"}),
            json!({"part": "page2"}),
            json!({"part": "page3"}),
        ];
        assert!(plan_ocr_layers(&json!({"format": "xlsx"}), &pages, 32, "h").is_empty());
        let planned = plan_ocr_layers(&json!({"format": "pdf"}), &pages, 2, "abc");
        assert_eq!(planned.len(), 2);
        assert_eq!(planned[0]["part"], "ocr1");
        assert_eq!(planned[1]["base"], "page2");
        assert_eq!(parse_max_ocr_pages(None).unwrap(), DEFAULT_MAX_OCR_PAGES);
        assert_eq!(parse_max_ocr_pages(Some("2048")).unwrap(), 2048);
        assert!(parse_max_ocr_pages(Some("0")).is_err());
        assert!(parse_max_ocr_pages(Some("100001")).is_err());
        assert!(validate_channel_path("/run/ocr.sock").is_ok());
        assert!(validate_channel_path("rel.sock").is_err());
        assert!(validate_channel_path("/run/../bad.sock").is_err());
    }
}
