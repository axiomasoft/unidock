//! Backend trait and shared result types for PDF rendering and native glyph auditing.
use crate::protocol::RenderOptions;
use anyhow::Result;
use serde::Serialize;
use serde_json::Value;

#[derive(Debug, Clone, Serialize)]
pub struct InkCheckStats {
    pub dark_pixels: u64,
    pub total_pixels: u64,
    pub dark_ratio: f64,
    pub ink_bbox: Option<[u32; 4]>,
}

#[derive(Debug, Clone, Default, Serialize)]
pub struct NativeGlyphAudit {
    pub visible: String,
    pub hidden: String,
    pub glyph_count: usize,
    pub unmapped_count: usize,
    pub bad_unicode_count: usize,
    pub type3_count: usize,
    pub r_unmap: f64,
    pub r_bad: f64,
    pub r_type3: f64,
}

#[derive(Debug, Clone)]
pub struct InventoryResult {
    pub pages: usize,
    pub first_page_geometry: Value,
}

#[derive(Debug, Clone)]
pub struct PageRenderResult {
    pub width: u32,
    pub height: u32,
    pub png_bytes: Vec<u8>,
    pub geometry: Value,
    pub ink_check: Option<Value>,
    pub native: Option<Value>,
    pub stripped_sig_annots: usize,
}

pub trait RenderBackend {
    fn name(&self) -> &'static str;
    fn inventory(&self, pdf_bytes: &[u8]) -> Result<InventoryResult>;
    fn render(&self, pdf_bytes: &[u8], opts: &RenderOptions) -> Result<PageRenderResult>;

    fn inventory_owned(&self, pdf_bytes: Vec<u8>) -> Result<InventoryResult> {
        self.inventory(&pdf_bytes)
    }

    fn render_owned(&self, pdf_bytes: Vec<u8>, opts: &RenderOptions) -> Result<PageRenderResult> {
        self.render(&pdf_bytes, opts)
    }
}
