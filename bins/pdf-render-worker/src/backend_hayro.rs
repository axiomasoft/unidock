//! Pure-Rust zero-FS PDF renderer backend built on `hayro 0.7.1` + `hayro-syntax 0.7.2` + `png 0.18`.
use crate::{
    backend::{InkCheckStats, InventoryResult, NativeGlyphAudit, PageRenderResult, RenderBackend},
    native_visibility::Raster,
    protocol::{MAX_RENDER_PIXELS, RenderOptions},
    text_spans::{MAX_NATIVE_TEXT_BYTES, reading_order},
};
use anyhow::{Context, Result, ensure};
use hayro::{
    RenderCache, RenderSettings,
    hayro_interpret::InterpreterSettings,
    hayro_syntax::{
        Pdf,
        content::UntypedIter,
        object::{Array, Dict, Name, Object, String as PdfString},
        page::{Page, Rotation},
    },
    render,
    vello_cpu::color::palette::css::WHITE,
};
use serde_json::{Value, json};
use std::borrow::Cow;
use std::collections::BTreeSet;

#[derive(Clone, Copy, Default)]
struct TextState {
    mode: i64,
    unmapped: bool,
    type3: bool,
}

pub struct HayroBackend;

impl Default for HayroBackend {
    fn default() -> Self {
        Self::new()
    }
}

impl HayroBackend {
    pub fn new() -> Self {
        Self
    }
}

fn page_rotate_deg(rot: Rotation) -> i64 {
    match rot {
        Rotation::None => 0,
        Rotation::Horizontal => 90,
        Rotation::Flipped => 180,
        Rotation::FlippedHorizontal => 270,
    }
}

fn page_geometry(page_num: usize, page: &Page<'_>) -> Value {
    let mb = page.media_box();
    let cb = page.intersected_crop_box();
    let unit = page.raw().get::<f64>(b"UserUnit").unwrap_or(1.0);
    let obj_id = page
        .raw()
        .obj_id()
        .map_or([page_num as i32, 0], |o| [o.obj_number, o.gen_number]);
    json!({
        "object": obj_id,
        "rotate": page_rotate_deg(page.rotation()),
        "media": [mb.x0, mb.y0, mb.x1, mb.y1],
        "crop": [cb.x0, cb.y0, cb.x1, cb.y1],
        "unit": unit,
    })
}

fn count_sig_annotations(page: &Page<'_>) -> usize {
    let Some(annots) = page.raw().get::<Array<'_>>(b"Annots") else {
        return 0;
    };
    let mut count = 0usize;
    for d in annots.iter::<Dict<'_>>() {
        let is_widget = d.get::<Name<'_>>(b"Subtype").as_deref() == Some(b"Widget");
        let is_sig = d.get::<Name<'_>>(b"FT").as_deref() == Some(b"Sig");
        if is_widget && is_sig {
            count += 1;
        }
    }
    count
}

fn compute_ink_check(rgba: &[u8], width: u32, height: u32) -> InkCheckStats {
    let total = u64::from(width).saturating_mul(u64::from(height));
    let mut dark = 0u64;
    let mut min_x = u32::MAX;
    let mut min_y = u32::MAX;
    let mut max_x = 0u32;
    let mut max_y = 0u32;
    let row_bytes = (width as usize).saturating_mul(4);
    for (y, row) in rgba
        .chunks_exact(row_bytes)
        .take(height as usize)
        .enumerate()
    {
        let y_u32 = y as u32;
        for (x, px) in row
            .as_chunks::<4>()
            .0
            .iter()
            .take(width as usize)
            .enumerate()
        {
            if crate::native_visibility::is_ink(px[0], px[1], px[2]) {
                let x_u32 = x as u32;
                dark += 1;
                min_x = min_x.min(x_u32);
                min_y = min_y.min(y_u32);
                max_x = max_x.max(x_u32);
                max_y = max_y.max(y_u32);
            }
        }
    }
    let bbox = if dark > 0 {
        Some([min_x, min_y, max_x + 1, max_y + 1])
    } else {
        None
    };
    let dark_ratio = if total > 0 {
        dark as f64 / total as f64
    } else {
        0.0
    };
    InkCheckStats {
        dark_pixels: dark,
        total_pixels: total,
        dark_ratio,
        ink_bbox: bbox,
    }
}

fn collect_font_audit(page: &Page<'_>) -> (BTreeSet<Vec<u8>>, BTreeSet<Vec<u8>>) {
    let mut type3_fonts = BTreeSet::new();
    let mut missing_tounicode = BTreeSet::new();
    if let Some(fonts_dict) = page
        .raw()
        .get::<Dict<'_>>(b"Resources")
        .and_then(|r| r.get::<Dict<'_>>(b"Font"))
    {
        for (name, _) in fonts_dict.entries() {
            if let Some(fdict) = fonts_dict.get::<Dict<'_>>(name.as_ref()) {
                let subtype = fdict.get::<Name<'_>>(b"Subtype");
                if subtype.as_deref() == Some(b"Type3") {
                    type3_fonts.insert(name.as_ref().to_vec());
                }
                let is_standard_base = matches!(
                    fdict.get::<Name<'_>>(b"BaseFont").as_deref(),
                    Some(b"Helvetica" | b"Helvetica-Bold" | b"Times-Roman" | b"Courier")
                );
                if !fdict.contains_key(b"ToUnicode") && !is_standard_base {
                    missing_tounicode.insert(name.as_ref().to_vec());
                }
            }
        }
    }
    (type3_fonts, missing_tounicode)
}

#[derive(Default)]
struct NativeRuns {
    parts: Vec<String>,
    visible_bytes: usize,
    audit: NativeGlyphAudit,
}

impl NativeRuns {
    fn consume(&mut self, s: &PdfString<'_>, state: TextState) {
        let bytes = s.as_bytes();
        let text: Cow<'_, str> = if bytes.starts_with(&[0xFE, 0xFF]) {
            let u16s: Vec<u16> = bytes[2..]
                .as_chunks::<2>()
                .0
                .iter()
                .map(|c| u16::from_be_bytes([c[0], c[1]]))
                .collect();
            Cow::Owned(String::from_utf16_lossy(&u16s))
        } else {
            String::from_utf8_lossy(bytes)
        };
        let n = text.chars().count();
        self.audit.glyph_count += n;
        if state.unmapped {
            self.audit.unmapped_count += n;
        }
        if state.type3 {
            self.audit.type3_count += n;
        }
        for ch in text.chars() {
            if ch == '\u{FFFD}'
                || ('\u{E000}'..='\u{F8FF}').contains(&ch)
                || (ch.is_control() && !matches!(ch, '\n' | '\r' | '\t'))
            {
                self.audit.bad_unicode_count += 1;
            }
        }
        if matches!(state.mode, 3 | 7) {
            self.append_hidden(&text);
        } else if !text.is_empty() {
            self.visible_bytes = self
                .visible_bytes
                .saturating_add(text.len() + usize::from(!self.parts.is_empty()));
            if self.visible_bytes <= MAX_NATIVE_TEXT_BYTES {
                self.parts.push(text.into_owned());
            }
        }
    }

    fn append_hidden(&mut self, text: &str) {
        let hidden = &mut self.audit.hidden;
        if hidden.len() >= MAX_NATIVE_TEXT_BYTES || text.is_empty() {
            return;
        }
        if !hidden.is_empty() {
            hidden.push(' ');
        }
        let end = text.floor_char_boundary(MAX_NATIVE_TEXT_BYTES - hidden.len());
        hidden.push_str(&text[..end]);
    }

    fn finish(mut self, page: &Page<'_>, raster: &Raster<'_>) -> NativeGlyphAudit {
        let audit = &mut self.audit;
        let denom = audit.glyph_count.max(1) as f64;
        audit.r_unmap = audit.unmapped_count as f64 / denom;
        audit.r_bad = audit.bad_unicode_count as f64 / denom;
        audit.r_type3 = audit.type3_count as f64 / denom;
        if self.visible_bytes <= MAX_NATIVE_TEXT_BYTES {
            audit.visible = reading_order(page, &self.parts, raster).unwrap_or_default();
        }
        self.audit
    }
}

fn audit_native_text(page: &Page<'_>, raster: &Raster<'_>) -> NativeGlyphAudit {
    let Some(stream) = page.page_stream() else {
        return NativeGlyphAudit::default();
    };
    let (type3_fonts, missing_tounicode) = collect_font_audit(page);
    let mut iter = UntypedIter::new(stream);
    let mut state = TextState::default();
    let mut saved = Vec::new();
    let mut runs = NativeRuns::default();
    while let Some(instr) = iter.next() {
        let op: &[u8] = instr.operator;
        match op {
            b"q" if saved.len() < MAX_NATIVE_TEXT_BYTES / size_of::<TextState>() => {
                saved.push(state)
            }
            b"q" => return NativeGlyphAudit::default(),
            b"Q" => state = saved.pop().unwrap_or_default(),
            b"Tr" => {
                if let Some(Object::Number(n)) = instr.operands().next() {
                    state.mode = n.as_i64();
                }
            }
            b"Tf" => {
                if let Some(Object::Name(n)) = instr.operands().next() {
                    state.type3 = type3_fonts.contains(n.as_ref());
                    state.unmapped = missing_tounicode.contains(n.as_ref());
                }
            }
            b"Tj" | b"'" | b"\"" => {
                for o in instr.operands() {
                    if let Object::String(s) = o {
                        runs.consume(s, state);
                    }
                }
            }
            b"TJ" => {
                for o in instr.operands() {
                    if let Object::Array(arr) = o {
                        for elem in arr.iter::<PdfString<'_>>() {
                            runs.consume(&elem, state);
                        }
                    }
                }
            }
            _ => {}
        }
    }
    runs.finish(page, raster)
}

fn encode_rgba_png(rgba: &[u8], width: u32, height: u32) -> Result<Vec<u8>> {
    let mut out = Vec::with_capacity((width as usize).saturating_mul(height as usize));
    {
        let mut encoder = png::Encoder::new(&mut out, width, height);
        encoder.set_color(png::ColorType::Rgba);
        encoder.set_depth(png::BitDepth::Eight);
        encoder.set_compression(png::Compression::Fast);
        encoder.set_filter(png::Filter::Sub);
        let mut writer = encoder.write_header()?;
        writer.write_image_data(rgba)?;
    }
    Ok(out)
}

fn crop_rgba(
    src: &[u8],
    src_w: u32,
    src_h: u32,
    x: u32,
    y: u32,
    w: u32,
    h: u32,
) -> (Vec<u8>, u32, u32) {
    let x0 = x.min(src_w);
    let y0 = y.min(src_h);
    let cw = w.min(src_w.saturating_sub(x0)).max(1);
    let ch = h.min(src_h.saturating_sub(y0)).max(1);
    let mut out = vec![255u8; (cw as usize) * (ch as usize) * 4];
    for row in 0..ch {
        let sy = (y0 + row) as usize;
        if sy >= src_h as usize {
            break;
        }
        let s_start = (sy * (src_w as usize) + (x0 as usize)) * 4;
        let len = (cw as usize) * 4;
        if s_start + len <= src.len() {
            let d_start = (row as usize) * len;
            out[d_start..d_start + len].copy_from_slice(&src[s_start..s_start + len]);
        }
    }
    (out, cw, ch)
}

impl RenderBackend for HayroBackend {
    fn name(&self) -> &'static str {
        "hayro-0.7.1-zero-fs"
    }

    fn inventory(&self, pdf_bytes: &[u8]) -> Result<InventoryResult> {
        self.inventory_owned(pdf_bytes.to_vec())
    }

    fn inventory_owned(&self, pdf_bytes: Vec<u8>) -> Result<InventoryResult> {
        let pdf = Pdf::new(pdf_bytes).map_err(|e| anyhow::anyhow!("pdf_load:{e:?}"))?;
        let pages = pdf.pages();
        let first_geo = pages
            .first()
            .map(|p| page_geometry(1, p))
            .unwrap_or(Value::Null);
        Ok(InventoryResult {
            pages: pages.len(),
            first_page_geometry: first_geo,
        })
    }

    fn render(&self, pdf_bytes: &[u8], opts: &RenderOptions) -> Result<PageRenderResult> {
        ensure!(opts.page >= 1, "page_out_of_range:{}", opts.page);
        self.render_owned(pdf_bytes.to_vec(), opts)
    }

    fn render_owned(&self, pdf_bytes: Vec<u8>, opts: &RenderOptions) -> Result<PageRenderResult> {
        ensure!(opts.page >= 1, "page_out_of_range:{}", opts.page);
        let pdf = Pdf::new(pdf_bytes).map_err(|e| anyhow::anyhow!("pdf_load:{e:?}"))?;
        let page = pdf
            .pages()
            .get(opts.page - 1)
            .with_context(|| format!("page_out_of_range:{}", opts.page))?;
        let scale = opts.dpi as f32 / 72.0;
        let (pw, ph) = page.render_dimensions();
        let full_w = (pw * scale).floor().max(1.0) as u32;
        let full_h = (ph * scale).floor().max(1.0) as u32;
        ensure!(
            full_w <= u16::MAX as u32 && full_h <= u16::MAX as u32,
            "render_dim_overflow"
        );
        let full_pixels = u64::from(full_w).saturating_mul(u64::from(full_h));
        ensure!(full_pixels <= MAX_RENDER_PIXELS, "pixel_limit");

        let stripped_sig_annots = if opts.strip_annotations {
            count_sig_annotations(page)
        } else {
            0
        };
        let cache = RenderCache::new();
        let interp = InterpreterSettings::default();
        let pixmap = render(
            page,
            &cache,
            &interp,
            &RenderSettings {
                x_scale: scale,
                y_scale: scale,
                width: Some(full_w as u16),
                height: Some(full_h as u16),
                bg_color: WHITE,
            },
        );
        let raw_bytes = pixmap.data_as_u8_slice();
        let (rgba, out_w, out_h): (Cow<'_, [u8]>, u32, u32) =
            if let Some([tx, ty, tw, th]) = opts.tile {
                let (buf, cw, ch) = crop_rgba(raw_bytes, full_w, full_h, tx, ty, tw, th);
                (Cow::Owned(buf), cw, ch)
            } else {
                (Cow::Borrowed(raw_bytes), full_w, full_h)
            };
        let ink_check = if opts.ink_check {
            Some(serde_json::to_value(compute_ink_check(
                rgba.as_ref(),
                out_w,
                out_h,
            ))?)
        } else {
            None
        };
        let native = if opts.extract_native {
            let raster = Raster {
                rgba: raw_bytes,
                width: full_w,
                height: full_h,
                scale,
            };
            Some(serde_json::to_value(audit_native_text(page, &raster))?)
        } else {
            None
        };
        let png_bytes = encode_rgba_png(rgba.as_ref(), out_w, out_h)?;
        Ok(PageRenderResult {
            width: out_w,
            height: out_h,
            png_bytes,
            geometry: page_geometry(opts.page, page),
            ink_check,
            native,
            stripped_sig_annots,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn render_rejects_page_zero_without_underflow_panic() {
        let backend = HayroBackend::new();
        let opts = RenderOptions {
            page: 0,
            dpi: 72,
            tile: None,
            ink_check: false,
            extract_native: false,
            strip_annotations: false,
        };
        let err = backend.render(b"%PDF-1.4\n", &opts).unwrap_err();
        assert!(err.to_string().contains("page_out_of_range:0"));
    }
}
