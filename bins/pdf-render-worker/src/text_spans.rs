//! Pure-Rust PDF word-span coordinate extractor built on `hayro-interpret::Device`.
#![forbid(unsafe_code)]

use crate::MAX_SPANS_PER_PAGE;
use crate::native_visibility::{Background, visible_paint};
use anyhow::{Context, Result, ensure};
use hayro::{
    hayro_interpret::{
        BlendMode, ClipPath, Context as InterpContext, Device, GlyphDrawMode, Image,
        InterpreterCache, InterpreterSettings, Paint, PathDrawMode, TransformExt, font::Glyph,
        hayro_cmap::BfString, interpret_page,
    },
    hayro_syntax::{
        Pdf,
        page::{Page, Rotation},
    },
    vello_cpu::kurbo::{Affine, BezPath, Point, Rect, Shape},
};
use serde_json::{Value, json};
use std::sync::Arc;

pub(crate) const MAX_NATIVE_TEXT_BYTES: usize = 512 * 1024;
const MAX_PAGES: usize = 200;
const MAX_GLYPHS_PER_PAGE: usize = 65_536;

#[derive(Debug, Clone)]
struct RawGlyph {
    text: String,
    rect: Rect,
    origin: Point,
}

struct TextSpanCollector {
    glyphs: Vec<RawGlyph>,
    orderable: bool,
    bytes: usize,
    clips: usize,
    background: Background,
}

impl TextSpanCollector {
    fn new() -> Self {
        Self {
            glyphs: Vec::new(),
            orderable: true,
            bytes: 0,
            clips: 0,
            background: Background::default(),
        }
    }
}

fn glyph_text(glyph: &Glyph<'_>) -> Option<String> {
    match glyph.as_unicode()? {
        BfString::Char(ch) => Some(ch.to_string()),
        BfString::String(s) => Some(s),
    }
}

fn glyph_rect(glyph: &Glyph<'_>, total: Affine) -> (Rect, bool) {
    if let Glyph::Outline(og) = glyph {
        let r = (total * og.outline()).bounding_box();
        if r.width() > 0.01 && r.height() > 0.01 {
            return (r, true);
        }
    }
    let p0 = total * Point::new(0.0, -150.0);
    let p1 = total * Point::new(400.0, 750.0);
    (Rect::from_points(p0, p1), false)
}

impl<'a> Device<'a> for TextSpanCollector {
    fn set_soft_mask(&mut self, mask: Option<hayro::hayro_interpret::SoftMask<'a>>) {
        self.orderable &= mask.is_none();
    }
    fn set_blend_mode(&mut self, mode: BlendMode) {
        self.orderable &= mode == BlendMode::Normal;
    }
    fn draw_path(&mut self, path: &BezPath, transform: Affine, _: &Paint<'a>, mode: &PathDrawMode) {
        // Later painting can obscure previously drawn text.
        self.orderable =
            self.orderable && self.glyphs.is_empty() && self.background.path(path, transform, mode);
    }
    fn push_clip_path(&mut self, _: &ClipPath) {
        self.clips += 1;
    }
    fn push_transparency_group(
        &mut self,
        opacity: f32,
        mask: Option<hayro::hayro_interpret::SoftMask<'a>>,
        mode: BlendMode,
    ) {
        self.orderable &= opacity == 1.0 && mask.is_none() && mode == BlendMode::Normal;
    }
    fn draw_glyph(
        &mut self,
        glyph: &Glyph<'a>,
        transform: Affine,
        glyph_transform: Affine,
        paint: &Paint<'a>,
        draw_mode: &GlyphDrawMode,
    ) {
        if matches!(draw_mode, GlyphDrawMode::Invisible) {
            return;
        }
        if self.glyphs.len() >= MAX_GLYPHS_PER_PAGE {
            self.orderable = false;
            return;
        }
        let Some(text) = glyph_text(glyph) else {
            self.orderable = false;
            return;
        };
        self.bytes = self.bytes.saturating_add(text.len());
        if text.is_empty() || self.bytes > MAX_NATIVE_TEXT_BYTES {
            self.orderable = false;
            return;
        }
        let total = transform * glyph_transform;
        let [a, b, c, d, x, y] = total.as_coeffs();
        let (rect, outlined) = glyph_rect(glyph, total);
        // Page coordinates have their origin at the top left. Only horizontal,
        // upright text has a positive x scale and a negative y scale.
        self.orderable &= a > 0.0
            && b == 0.0
            && c == 0.0
            && d < 0.0
            && total.is_finite()
            && rect.is_finite()
            && self.clips == 0
            && matches!(draw_mode, GlyphDrawMode::Fill)
            && (outlined || text.trim().is_empty())
            && visible_paint(paint);
        self.glyphs.push(RawGlyph {
            text,
            rect,
            origin: Point::new(x, y),
        });
    }
    fn draw_image(&mut self, image: Image<'a, '_>, transform: Affine) {
        let rect = Rect::new(
            0.0,
            0.0,
            f64::from(image.width()),
            f64::from(image.height()),
        );
        self.orderable = self.orderable
            && self.glyphs.is_empty()
            && transform.is_finite()
            && self.background.add(transform.transform_rect_bbox(rect));
    }
    fn pop_clip_path(&mut self) {
        self.clips = self.clips.saturating_sub(1);
    }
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

fn collect_glyphs<'a>(
    page: &Page<'a>,
    cache: &InterpreterCache<'a>,
    settings: &InterpreterSettings,
) -> TextSpanCollector {
    let (w_pt, h_pt) = page.render_dimensions();
    let mut ctx = InterpContext::new(
        page.initial_transform(true).to_kurbo(),
        Rect::new(0.0, 0.0, w_pt as f64, h_pt as f64),
        cache,
        page.xref(),
        settings.clone(),
    );
    let mut collector = TextSpanCollector::new();
    interpret_page(page, &mut ctx, &mut collector);
    collector
}

struct NativeLine<'a> {
    text: &'a str,
    bounds: Rect,
}

impl<'a> NativeLine<'a> {
    // Match an entire source string to rendered glyphs, in paint order.
    // Never use a partial or approximate correspondence.
    fn consume(text: &'a str, glyphs: &mut std::slice::Iter<'_, RawGlyph>) -> Option<Self> {
        let first = glyphs.next()?;
        let mut tail = text.strip_prefix(&first.text)?;
        let mut bounds = first.rect;
        let mut last_x = first.origin.x;
        // Space boxes are synthetic and can be wider than their advance.
        let mut ink_right = if first.text.trim().is_empty() {
            f64::NEG_INFINITY
        } else {
            first.rect.x1
        };
        while !tail.is_empty() {
            let next = glyphs.next()?;
            if next.origin.y != first.origin.y || next.origin.x <= last_x {
                return None;
            }
            if !next.text.trim().is_empty() {
                if next.rect.x0 < ink_right {
                    return None;
                }
                ink_right = next.rect.x1;
            }
            last_x = next.origin.x;
            tail = tail.strip_prefix(&next.text)?;
            bounds = bounds.union(next.rect);
        }
        Some(Self { text, bounds })
    }
}

/// A missing order produces no visible candidate, leaving raster fallback
/// available. Hidden strings and audit counters are independent of this decision.
pub(crate) fn reading_order(
    page: &Page<'_>,
    parts: &[String],
    raster: &crate::native_visibility::Raster<'_>,
) -> Option<String> {
    if parts.is_empty()
        || parts.len() > MAX_GLYPHS_PER_PAGE
        || !matches!(page.rotation(), Rotation::None)
    {
        return None;
    }
    let collected = collect_glyphs(
        page,
        &InterpreterCache::new(),
        &InterpreterSettings::default(),
    );
    if !collected.orderable {
        return None;
    }
    let envelope = collected
        .glyphs
        .iter()
        .map(|g| g.rect)
        .reduce(|a, b| a.union(b))?;
    if !collected.background.clear_of(envelope) {
        return None;
    }
    let mut glyphs = collected.glyphs.iter();
    let (width, height) = page.render_dimensions();
    let mut left = 0.0_f64;
    let mut right = f64::from(width);
    let mut lines = Vec::with_capacity(parts.len());
    for text in parts {
        let line = NativeLine::consume(text, &mut glyphs)?;
        let r = line.bounds;
        if r.x0 < 0.0 || r.y0 < 0.0 || r.x1 > f64::from(width) || r.y1 > f64::from(height) {
            return None;
        }
        left = left.max(r.x0);
        right = right.min(r.x1);
        lines.push(line);
    }
    // A single column has a shared x interval and disjoint vertical bands.
    if glyphs.next().is_some() || left >= right {
        return None;
    }
    lines.sort_unstable_by(|a, b| a.bounds.y0.total_cmp(&b.bounds.y0));
    if lines.windows(2).any(|p| p[0].bounds.y1 > p[1].bounds.y0) {
        return None;
    }
    // Only scan after verifying disjoint glyphs and lines, so the total
    // area inspected is bounded by the raster even for a hostile stream.
    if collected
        .glyphs
        .iter()
        .any(|g| !g.text.trim().is_empty() && !raster.visible(g.rect))
    {
        return None;
    }
    Some(
        lines
            .iter()
            .map(|line| line.text)
            .collect::<Vec<_>>()
            .join(" "),
    )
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
        let collector = collect_glyphs(page, &cache, &settings);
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
