//! Pure-Rust PDF word-span coordinate extractor built on `hayro-interpret::Device`.
#![forbid(unsafe_code)]

use anyhow::{Context, Result, ensure};
use hayro::{
    hayro_interpret::{
        BlendMode, ClipPath, Context as InterpContext, Device, GlyphDrawMode, Image,
        InterpreterCache, InterpreterSettings, Paint, PathDrawMode, TransformExt, font::Glyph,
        hayro_cmap::BfString, interpret_page,
    },
    hayro_syntax::Pdf,
    vello_cpu::kurbo::{Affine, BezPath, Point, Rect, Shape},
};
use serde_json::{Value, json};
use std::sync::Arc;

const MAX_PAGES: usize = 200;
const MAX_GLYPHS_PER_PAGE: usize = 65_536;
const MAX_SPANS_PER_PAGE: usize = 8_192;

#[derive(Debug, Clone)]
struct RawGlyph {
    text: String,
    rect: Rect,
}

struct TextSpanCollector {
    glyphs: Vec<RawGlyph>,
}

impl TextSpanCollector {
    fn new() -> Self {
        Self { glyphs: Vec::new() }
    }
}

fn glyph_text(glyph: &Glyph<'_>) -> Option<String> {
    match glyph.as_unicode()? {
        BfString::Char(ch) => Some(ch.to_string()),
        BfString::String(s) => Some(s),
    }
}

fn glyph_rect(glyph: &Glyph<'_>, total: Affine) -> Rect {
    if let Glyph::Outline(og) = glyph {
        let r = (total * og.outline()).bounding_box();
        if r.width() > 0.01 && r.height() > 0.01 {
            return r;
        }
    }
    let p0 = total * Point::new(0.0, -150.0);
    let p1 = total * Point::new(400.0, 750.0);
    Rect::from_points(p0, p1)
}

impl<'a> Device<'a> for TextSpanCollector {
    fn set_soft_mask(&mut self, _: Option<hayro::hayro_interpret::SoftMask<'a>>) {}
    fn set_blend_mode(&mut self, _: BlendMode) {}
    fn draw_path(&mut self, _: &BezPath, _: Affine, _: &Paint<'a>, _: &PathDrawMode) {}
    fn push_clip_path(&mut self, _: &ClipPath) {}
    fn push_transparency_group(
        &mut self,
        _: f32,
        _: Option<hayro::hayro_interpret::SoftMask<'a>>,
        _: BlendMode,
    ) {
    }
    fn draw_glyph(
        &mut self,
        glyph: &Glyph<'a>,
        transform: Affine,
        glyph_transform: Affine,
        _: &Paint<'a>,
        draw_mode: &GlyphDrawMode,
    ) {
        if matches!(draw_mode, GlyphDrawMode::Invisible) || self.glyphs.len() >= MAX_GLYPHS_PER_PAGE
        {
            return;
        }
        let Some(text) = glyph_text(glyph) else {
            return;
        };
        if text.is_empty() {
            return;
        }
        let rect = glyph_rect(glyph, transform * glyph_transform);
        self.glyphs.push(RawGlyph { text, rect });
    }
    fn draw_image(&mut self, _: Image<'a, '_>, _: Affine) {}
    fn pop_clip_path(&mut self) {}
    fn pop_transparency_group(&mut self) {}
}

fn clamp_mpt(rect: Rect, width_mpt: f64, height_mpt: f64) -> [f64; 4] {
    let x0 = (rect.x0 * 1000.0).clamp(0.0, width_mpt);
    let y0 = (rect.y0 * 1000.0).clamp(0.0, height_mpt);
    let x1 = (rect.x1 * 1000.0).clamp(x0, width_mpt);
    let y1 = (rect.y1 * 1000.0).clamp(y0, height_mpt);
    [x0.round(), y0.round(), x1.round(), y1.round()]
}

fn flush_word(
    out: &mut Vec<Value>,
    text: &mut String,
    rect: &mut Option<Rect>,
    w_mpt: f64,
    h_mpt: f64,
) {
    if out.len() >= MAX_SPANS_PER_PAGE {
        text.clear();
        *rect = None;
        return;
    }
    let trimmed = text.trim();
    if !trimmed.is_empty()
        && let Some(r) = rect.take()
    {
        out.push(json!({
            "text": trimmed,
            "bbox": clamp_mpt(r, w_mpt, h_mpt),
        }));
    } else {
        *rect = None;
    }
    text.clear();
}

fn group_into_word_spans(glyphs: &[RawGlyph], width_mpt: f64, height_mpt: f64) -> Vec<Value> {
    let mut spans = Vec::new();
    let mut cur_text = String::new();
    let mut cur_rect: Option<Rect> = None;

    for g in glyphs {
        if g.text.chars().all(char::is_whitespace) {
            flush_word(
                &mut spans,
                &mut cur_text,
                &mut cur_rect,
                width_mpt,
                height_mpt,
            );
            continue;
        }
        let split = if let Some(prev) = cur_rect {
            let ref_h = prev.height().max(g.rect.height()).max(6.0);
            let cy_prev = 0.5 * (prev.y0 + prev.y1);
            let cy_cur = 0.5 * (g.rect.y0 + g.rect.y1);
            let y_jump = (cy_cur - cy_prev).abs() > ref_h * 0.55
                || ((cy_cur - cy_prev).abs() > 2.5 && ref_h < 4.5);
            let x_gap = g.rect.x0 - prev.x1;
            let x_break = x_gap > (ref_h * 0.45).max(3.0) || x_gap < -(ref_h * 0.9);
            y_jump || x_break
        } else {
            false
        };
        if split {
            flush_word(
                &mut spans,
                &mut cur_text,
                &mut cur_rect,
                width_mpt,
                height_mpt,
            );
        }
        cur_text.push_str(&g.text);
        cur_rect = Some(cur_rect.map_or(g.rect, |r| r.union(g.rect)));
    }
    flush_word(
        &mut spans,
        &mut cur_text,
        &mut cur_rect,
        width_mpt,
        height_mpt,
    );
    spans
}

pub fn extract_text_spans(pdf_bytes: Vec<u8>, target_page: Option<usize>) -> Result<Value> {
    let pdf =
        Pdf::new(Arc::new(pdf_bytes)).map_err(|e| anyhow::anyhow!("pdf_parse_failed:{e:?}"))?;
    let pages = pdf.pages();
    ensure!(!pages.is_empty(), "pdf_no_pages");
    if let Some(p) = target_page {
        ensure!(p >= 1 && p <= pages.len(), "page_out_of_range:{p}");
    }
    let cache = InterpreterCache::new();
    let settings = InterpreterSettings::default();
    let mut out_pages = Vec::new();

    let (start, end) = match target_page {
        Some(p) => (p - 1, p),
        None => (0, pages.len().min(MAX_PAGES)),
    };
    for idx in start..end {
        let page = pages.get(idx).context("page_missing")?;
        let (w_pt, h_pt) = page.render_dimensions();
        let w_mpt = (w_pt as f64 * 1000.0).max(1.0);
        let h_mpt = (h_pt as f64 * 1000.0).max(1.0);
        let initial_transform = page.initial_transform(true).to_kurbo();
        let mut ctx = InterpContext::new(
            initial_transform,
            Rect::new(0.0, 0.0, w_pt as f64, h_pt as f64),
            &cache,
            page.xref(),
            settings.clone(),
        );
        let mut collector = TextSpanCollector::new();
        interpret_page(page, &mut ctx, &mut collector);
        let spans = group_into_word_spans(&collector.glyphs, w_mpt, h_mpt);
        out_pages.push(json!({
            "page": idx + 1,
            "width_mpt": w_mpt.round(),
            "height_mpt": h_mpt.round(),
            "spans": spans,
        }));
    }
    Ok(json!({ "pages": out_pages }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use lopdf::{Document, Object, Stream, dictionary};

    fn make_sample_pdf() -> Vec<u8> {
        let mut doc = Document::with_version("1.5");
        let pages_id = doc.new_object_id();
        let font_id = doc.add_object(dictionary! {
            "Type" => "Font",
            "Subtype" => "Type1",
            "BaseFont" => "Helvetica",
        });
        let resources_id = doc.add_object(dictionary! {
            "Font" => dictionary! { "F1" => font_id },
        });
        let content = Stream::new(
            dictionary! {},
            b"BT /F1 12 Tf 72 720 Td (Hello World 123.45) Tj ET".to_vec(),
        );
        let content_id = doc.add_object(content);
        let page_id = doc.add_object(dictionary! {
            "Type" => "Page",
            "Parent" => pages_id,
            "MediaBox" => vec![0.into(), 0.into(), 595.into(), 842.into()],
            "Resources" => resources_id,
            "Contents" => content_id,
        });
        doc.objects.insert(
            pages_id,
            Object::Dictionary(dictionary! {
                "Type" => "Pages",
                "Kids" => vec![page_id.into()],
                "Count" => 1,
            }),
        );
        let catalog_id = doc.add_object(dictionary! {
            "Type" => "Catalog",
            "Pages" => pages_id,
        });
        doc.trailer.set("Root", catalog_id);
        let mut out = Vec::new();
        doc.save_to(&mut out).unwrap();
        out
    }

    #[test]
    fn extracts_word_spans_in_top_left_mpt() -> Result<()> {
        let res = extract_text_spans(make_sample_pdf(), Some(1))?;
        let spans = res["pages"][0]["spans"].as_array().unwrap();
        let texts: Vec<&str> = spans.iter().filter_map(|s| s["text"].as_str()).collect();
        assert_eq!(texts, vec!["Hello", "World", "123.45"]);
        let b0 = &spans[0]["bbox"];
        let x0 = b0[0].as_f64().unwrap();
        let y0 = b0[1].as_f64().unwrap();
        let x1 = b0[2].as_f64().unwrap();
        let y1 = b0[3].as_f64().unwrap();
        assert!(x1 > x0 && y1 > y0);
        assert!(
            y0 > 90_000.0 && y0 < 130_000.0,
            "unexpected top-left y0={y0}"
        );
        Ok(())
    }
}
