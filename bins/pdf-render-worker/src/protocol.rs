//! Framed stdin/stdout wire protocol for `pdf-render-worker` (`pdf-render/1`).
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::io::{Read, Write};

pub const PROTOCOL_VERSION: &str = "pdf-render/1";
pub const MAX_HEADER_BYTES: usize = 65_536;
pub const MAX_PDF_BYTES: usize = 512 << 20;
pub const MAX_RENDER_PIXELS: u64 = 64_000_000;
pub const MAX_TILE_DIM: u32 = 2048;
pub const MIN_DPI: u32 = 72;
pub const MAX_DPI: u32 = 600;

#[derive(Debug, Clone, Deserialize)]
pub struct RenderOptions {
    pub page: usize,
    pub dpi: u32,
    #[serde(default)]
    pub tile: Option<[u32; 4]>,
    #[serde(default)]
    pub strip_annotations: bool,
    #[serde(default = "default_true")]
    pub extract_native: bool,
    #[serde(default = "default_true")]
    pub ink_check: bool,
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Clone)]
pub enum Request {
    Describe,
    Inventory,
    Render(RenderOptions),
    TextSpans { page: Option<usize> },
    Unknown,
}

#[derive(Debug, Deserialize)]
struct WireHeader {
    op: String,
    #[serde(default)]
    pdf_bytes: usize,
    #[serde(default)]
    page: Option<usize>,
    #[serde(default)]
    dpi: Option<u32>,
    #[serde(default)]
    tile: Option<[u32; 4]>,
    #[serde(default)]
    strip_annotations: bool,
    #[serde(default = "default_true")]
    extract_native: bool,
    #[serde(default = "default_true")]
    ink_check: bool,
}

#[derive(Debug, Serialize)]
pub struct ResponseMeta {
    pub ok: bool,
    pub op: String,
    pub backend: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pages: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub page: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub width: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub height: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub dpi: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub geometry: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ink_check: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub native: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub text_spans: Option<Value>,
    pub stripped_sig_annots: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub manifest: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

pub fn read_request(reader: &mut impl Read) -> Result<(Request, Vec<u8>)> {
    let mut len_buf = [0u8; 4];
    reader.read_exact(&mut len_buf).context("header_len")?;
    let hdr_len = u32::from_be_bytes(len_buf) as usize;
    ensure!(hdr_len > 0 && hdr_len <= MAX_HEADER_BYTES, "header_limit");
    let mut hdr_buf = vec![0u8; hdr_len];
    reader.read_exact(&mut hdr_buf).context("header_body")?;
    let hdr: WireHeader = serde_json::from_slice(&hdr_buf).context("header_json")?;
    ensure!(hdr.pdf_bytes <= MAX_PDF_BYTES, "pdf_limit");

    let mut pdf_bytes = Vec::new();
    if hdr.pdf_bytes > 0 {
        pdf_bytes.try_reserve_exact(hdr.pdf_bytes)?;
        pdf_bytes.resize(hdr.pdf_bytes, 0);
        reader.read_exact(&mut pdf_bytes).context("pdf_body")?;
    }

    let req = match hdr.op.as_str() {
        "describe" => Request::Describe,
        "inventory" => Request::Inventory,
        "text_spans" => {
            if let Some(p) = hdr.page {
                ensure!(p >= 1, "invalid_page");
            }
            Request::TextSpans { page: hdr.page }
        }
        "render" => {
            let page = hdr.page.context("missing_page")?;
            let dpi = hdr.dpi.unwrap_or(150);
            ensure!(page >= 1, "invalid_page");
            ensure!((MIN_DPI..=MAX_DPI).contains(&dpi), "invalid_dpi");
            if let Some([_x, _y, w, h]) = hdr.tile {
                ensure!(
                    w > 0 && h > 0 && w <= MAX_TILE_DIM && h <= MAX_TILE_DIM,
                    "invalid_tile"
                );
            }
            Request::Render(RenderOptions {
                page,
                dpi,
                tile: hdr.tile,
                strip_annotations: hdr.strip_annotations,
                extract_native: hdr.extract_native,
                ink_check: hdr.ink_check,
            })
        }
        other if !other.is_empty() => Request::Unknown,
        _ => bail!("empty_op"),
    };
    Ok((req, pdf_bytes))
}

pub fn write_response(
    writer: &mut impl Write,
    meta: &ResponseMeta,
    png_bytes: &[u8],
) -> Result<()> {
    let meta_bytes = serde_json::to_vec(meta)?;
    let meta_len = u32::try_from(meta_bytes.len()).context("meta_overflow")?;
    let png_len = u32::try_from(png_bytes.len()).context("png_overflow")?;
    writer.write_all(&meta_len.to_be_bytes())?;
    writer.write_all(&meta_bytes)?;
    writer.write_all(&png_len.to_be_bytes())?;
    if !png_bytes.is_empty() {
        writer.write_all(png_bytes)?;
    }
    writer.flush()?;
    Ok(())
}
