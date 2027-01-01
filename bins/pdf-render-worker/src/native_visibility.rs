//! Conservative paint bounds used only for the native text candidate.
#![forbid(unsafe_code)]

use hayro::{
    hayro_interpret::{Paint, PathDrawMode},
    vello_cpu::kurbo::{Affine, BezPath, ParamCurveExtrema, Rect, Shape},
};

pub(crate) fn is_ink(r: u8, g: u8, b: u8) -> bool {
    let lum = (u32::from(r) * 299 + u32::from(g) * 587 + u32::from(b) * 114) / 1000;
    lum < 245
}

pub(crate) fn visible_paint(paint: &Paint<'_>) -> bool {
    let Paint::Color(color) = paint else {
        return false;
    };
    let [r, g, b, a] = color.to_rgba().to_rgba8();
    a == u8::MAX && is_ink(r, g, b)
}

#[derive(Default)]
pub(crate) struct Background {
    areas: Vec<Rect>,
}

impl Background {
    pub(crate) fn add(&mut self, area: Rect) -> bool {
        if !area.is_finite() || self.areas.len() >= crate::MAX_SPANS_PER_PAGE {
            return false;
        }
        self.areas.push(area);
        true
    }

    pub(crate) fn path(&mut self, path: &BezPath, transform: Affine, mode: &PathDrawMode) -> bool {
        if !transform.is_finite() || !path.is_finite() {
            return false;
        }
        match mode {
            PathDrawMode::Fill(_) => self.add(transform.transform_rect_bbox(path.bounding_box())),
            PathDrawMode::Stroke(stroke) => {
                // Bound each edge separately so that the interior of a frame
                // remains available. Include square caps and miter joins.
                if !stroke.line_width.is_finite() || !stroke.miter_limit.is_finite() {
                    return false;
                }
                let radius = f64::from(stroke.line_width.abs()) / 2.0
                    * f64::from(stroke.miter_limit.abs()).max(std::f64::consts::SQRT_2);
                path.segments().all(|seg| {
                    let rect = ParamCurveExtrema::bounding_box(&seg).inflate(radius, radius);
                    // Hairline strokes can cover a device pixel at minimum DPI.
                    self.add(transform.transform_rect_bbox(rect).inflate(1.0, 1.0))
                })
            }
        }
    }

    pub(crate) fn clear_of(&self, glyphs: Rect) -> bool {
        // A single conservative text envelope avoids a glyph × path loop.
        self.areas
            .iter()
            .all(|area| area.intersect(glyphs).is_zero_area())
    }
}

/// Full-page raster produced by this render, before any tile is cropped.
pub(crate) struct Raster<'a> {
    pub rgba: &'a [u8],
    pub width: u32,
    pub height: u32,
    pub scale: f32,
}

impl Raster<'_> {
    /// An outline alone does not establish that the glyph reached a pixel.
    pub fn visible(&self, rect: Rect) -> bool {
        let scale = f64::from(self.scale);
        if rect.width() * scale < 1.0 || rect.height() * scale < 1.0 {
            return false;
        }
        let x0 = (rect.x0 * scale).floor() as usize;
        let x1 = ((rect.x1 * scale).ceil() as usize).min(self.width as usize);
        let y0 = (rect.y0 * scale).floor() as usize;
        let y1 = ((rect.y1 * scale).ceil() as usize).min(self.height as usize);
        if x0 >= x1 || y0 >= y1 {
            return false;
        }
        (y0..y1).any(|y| {
            let start = (y * self.width as usize + x0) * 4;
            self.rgba[start..start + (x1 - x0) * 4]
                .as_chunks::<4>()
                .0
                .iter()
                .any(|px| is_ink(px[0], px[1], px[2]))
        })
    }
}
