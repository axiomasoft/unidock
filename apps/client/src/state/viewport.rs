//! Pure coordinate math, pan/zoom state, and nested bbox hit-testing for the page canvas.

use cpui::{Bitmap, Rect};

use crate::api::SnapshotPage;

#[derive(Debug, Clone)]
pub struct ViewportState {
    pub zoom: f32,
    pub pan_x: f32,
    pub pan_y: f32,
    pub fit_mode: bool,
    pub show_overlays: bool,
    pub rotation_cw: u16,
    pub dragging: bool,
    pub drag_origin: (f32, f32),
    pub pan_origin: (f32, f32),
    pub hovered_block_id: Option<String>,
    pub inspector_hovered_block_id: Option<String>,
    pub hovered_row: Option<(String, usize)>,
    pub inspector_hovered_row: Option<(String, usize)>,
    pub selected_block_id: Option<String>,
    pub selected_row: Option<(String, usize)>,
    pub scroll_to_block_id: Option<String>,
    pub last_canvas_rect: Option<Rect>,
    pub revision: u64,
}

impl Default for ViewportState {
    fn default() -> Self {
        Self {
            zoom: 1.0,
            pan_x: 0.0,
            pan_y: 0.0,
            fit_mode: true,
            show_overlays: true,
            rotation_cw: 0,
            dragging: false,
            drag_origin: (0.0, 0.0),
            pan_origin: (0.0, 0.0),
            hovered_block_id: None,
            inspector_hovered_block_id: None,
            hovered_row: None,
            inspector_hovered_row: None,
            selected_block_id: None,
            selected_row: None,
            scroll_to_block_id: None,
            last_canvas_rect: None,
            revision: 1,
        }
    }
}

pub fn normalize_rotation_cw(deg: u16) -> u16 {
    match deg % 360 {
        90 => 90,
        180 => 180,
        270 => 270,
        _ => 0,
    }
}

/// Lossless pixel-exact RGBA rotation (`0 | 90 | 180 | 270` degrees clockwise).
pub fn rotate_bitmap_cw(src: &Bitmap, rotation_cw: u16) -> Bitmap {
    let rot = normalize_rotation_cw(rotation_cw);
    if rot == 0 {
        return src.clone();
    }
    let (w, h) = src.size();
    let rgba = src.rgba();
    let (uw, uh) = (w as usize, h as usize);
    let (out_w, out_h) = if rot == 180 { (w, h) } else { (h, w) };
    let out_stride = out_w as usize;
    let mut out = vec![0u8; uw * uh * 4];
    for y in 0..uh {
        for x in 0..uw {
            let (dx, dy) = match rot {
                90 => (uh - 1 - y, x),
                180 => (uw - 1 - x, uh - 1 - y),
                270 => (y, uw - 1 - x),
                _ => (x, y),
            };
            let s = (y * uw + x) * 4;
            let d = (dy * out_stride + dx) * 4;
            out[d..d + 4].copy_from_slice(&rgba[s..s + 4]);
        }
    }
    Bitmap::from_rgba(out_w, out_h, out).unwrap_or_else(|| src.clone())
}

impl ViewportState {
    pub fn bump(&mut self) {
        self.revision = self.revision.wrapping_add(1);
    }

    pub fn reset_fit(&mut self) {
        self.fit_mode = true;
        self.zoom = 1.0;
        self.pan_x = 0.0;
        self.pan_y = 0.0;
        self.bump();
    }

    pub fn set_actual_size(&mut self) {
        self.fit_mode = false;
        self.zoom = 1.0;
        self.pan_x = 0.0;
        self.pan_y = 0.0;
        self.bump();
    }

    pub fn set_rotation(&mut self, deg_cw: u16) {
        let next = normalize_rotation_cw(deg_cw);
        if next != self.rotation_cw {
            self.rotation_cw = next;
            self.reset_fit();
        }
    }

    pub fn rotate_by(&mut self, delta_cw: i16) {
        let next = (i32::from(self.rotation_cw) + i32::from(delta_cw)).rem_euclid(360) as u16;
        self.set_rotation(next);
    }

    pub fn fit_scale(canvas_rect: Rect, img_w: f32, img_h: f32) -> f32 {
        let pad = 24.0;
        let avail_w = (canvas_rect.w - pad).max(32.0);
        let avail_h = (canvas_rect.h - pad).max(32.0);
        let sx = avail_w / img_w.max(1.0);
        let sy = avail_h / img_h.max(1.0);
        sx.min(sy).clamp(0.05, 8.0)
    }

    pub fn effective_scale(&self, canvas_rect: Rect, img_w: f32, img_h: f32) -> f32 {
        if self.fit_mode {
            Self::fit_scale(canvas_rect, img_w, img_h) * self.zoom
        } else {
            self.zoom.clamp(0.1, 8.0)
        }
    }

    pub fn image_rect(&self, canvas_rect: Rect, img_w: f32, img_h: f32) -> Rect {
        let scale = self.effective_scale(canvas_rect, img_w, img_h);
        let draw_w = img_w * scale;
        let draw_h = img_h * scale;
        let cx = canvas_rect.x + (canvas_rect.w - draw_w) * 0.5 + self.pan_x;
        let cy = canvas_rect.y + (canvas_rect.h - draw_h) * 0.5 + self.pan_y;
        Rect::new(cx, cy, draw_w, draw_h)
    }

    pub fn zoom_at(
        &mut self,
        canvas_rect: Rect,
        cursor: (f32, f32),
        img_w: f32,
        img_h: f32,
        factor: f32,
    ) {
        let old_rect = self.image_rect(canvas_rect, img_w, img_h);
        let rel_x = (cursor.0 - old_rect.x) / old_rect.w.max(1.0);
        let rel_y = (cursor.1 - old_rect.y) / old_rect.h.max(1.0);
        let next_zoom = (self.zoom * factor).clamp(0.2, 8.0);
        if (next_zoom - self.zoom).abs() < 1e-4 {
            return;
        }
        self.zoom = next_zoom;
        let new_rect = self.image_rect(canvas_rect, img_w, img_h);
        let target_x = cursor.0 - rel_x * new_rect.w;
        let target_y = cursor.1 - rel_y * new_rect.h;
        self.pan_x += target_x - new_rect.x;
        self.pan_y += target_y - new_rect.y;
        self.bump();
    }

    pub fn mpt_to_screen_rotated(
        bbox_mpt: [f64; 4],
        page_w_mpt: f64,
        page_h_mpt: f64,
        img_rect: Rect,
        rotation_cw: u16,
    ) -> Rect {
        let pw = page_w_mpt.max(1.0);
        let ph = page_h_mpt.max(1.0);
        let u0 = (bbox_mpt[0] / pw).clamp(0.0, 1.0) as f32;
        let v0 = (bbox_mpt[1] / ph).clamp(0.0, 1.0) as f32;
        let u1 = (bbox_mpt[2] / pw).clamp(0.0, 1.0) as f32;
        let v1 = (bbox_mpt[3] / ph).clamp(0.0, 1.0) as f32;
        let (x0, y0, x1, y1) = match normalize_rotation_cw(rotation_cw) {
            90 => (1.0 - v1, u0, 1.0 - v0, u1),
            180 => (1.0 - u1, 1.0 - v1, 1.0 - u0, 1.0 - v0),
            270 => (v0, 1.0 - u1, v1, 1.0 - u0),
            _ => (u0, v0, u1, v1),
        };
        let sx0 = img_rect.x + x0 * img_rect.w;
        let sy0 = img_rect.y + y0 * img_rect.h;
        let sx1 = img_rect.x + x1 * img_rect.w;
        let sy1 = img_rect.y + y1 * img_rect.h;
        Rect::new(sx0, sy0, (sx1 - sx0).max(2.0), (sy1 - sy0).max(2.0))
    }

    pub fn mpt_to_screen(
        bbox_mpt: [f64; 4],
        page_w_mpt: f64,
        page_h_mpt: f64,
        img_rect: Rect,
    ) -> Rect {
        Self::mpt_to_screen_rotated(bbox_mpt, page_w_mpt, page_h_mpt, img_rect, 0)
    }

    /// Returns the smallest-area block whose rotated bbox contains `cursor`.
    pub fn hit_test(
        cursor: (f32, f32),
        page: &SnapshotPage,
        img_rect: Rect,
        rotation_cw: u16,
    ) -> Option<String> {
        let mut best: Option<(f32, &str)> = None;
        for blk in &page.blocks {
            let r = Self::mpt_to_screen_rotated(
                blk.bbox,
                page.width_mpt,
                page.height_mpt,
                img_rect,
                rotation_cw,
            );
            if r.contains(cursor.0, cursor.1) {
                let area = r.w * r.h;
                if best.is_none_or(|(best_area, _)| area < best_area) {
                    best = Some((area, blk.block_id.as_str()));
                }
            }
        }
        best.map(|(_, id)| id.to_string())
    }

    /// Returns the smallest-area overlay box containing `cursor` (shared across PDF & Office print views).
    pub fn hit_test_boxes(
        cursor: (f32, f32),
        boxes: &[crate::api::PreviewOverlayBox],
        page_w_mpt: f64,
        page_h_mpt: f64,
        img_rect: Rect,
        rotation_cw: u16,
    ) -> Option<crate::api::PreviewOverlayBox> {
        let mut best: Option<(f32, &crate::api::PreviewOverlayBox)> = None;
        for bx in boxes {
            let r =
                Self::mpt_to_screen_rotated(bx.bbox, page_w_mpt, page_h_mpt, img_rect, rotation_cw);
            if r.contains(cursor.0, cursor.1) {
                let area = r.w * r.h;
                if best.is_none_or(|(best_area, _)| area < best_area) {
                    best = Some((area, bx));
                }
            }
        }
        best.map(|(_, bx)| bx.clone())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::SnapshotBlock;

    fn block(id: &str, bbox: [f64; 4]) -> SnapshotBlock {
        SnapshotBlock {
            block_id: id.into(),
            role: "paragraph".into(),
            bbox,
            pdf_mpt: Some(bbox),
            text: id.into(),
            visibility: "visible".into(),
            criticality: "normal".into(),
            value_state: None,
            address_ref: None,
            table: None,
        }
    }

    #[test]
    fn maps_mpt_coords_and_picks_smallest_nested_bbox() {
        let page = SnapshotPage {
            page: 1,
            width_mpt: 1000.0,
            height_mpt: 2000.0,
            rotation: 0,
            global_modifiers: vec![],
            blocks: vec![
                block("outer", [0.0, 0.0, 1000.0, 2000.0]),
                block("inner", [200.0, 400.0, 600.0, 800.0]),
            ],
        };
        let img = Rect::new(100.0, 50.0, 500.0, 1000.0);
        let mapped =
            ViewportState::mpt_to_screen([200.0, 400.0, 600.0, 800.0], 1000.0, 2000.0, img);
        assert!((mapped.x - 200.0).abs() < 0.01);
        assert!((mapped.y - 250.0).abs() < 0.01);
        assert!((mapped.w - 200.0).abs() < 0.01);
        assert!((mapped.h - 200.0).abs() < 0.01);

        assert_eq!(
            ViewportState::hit_test((250.0, 300.0), &page, img, 0).as_deref(),
            Some("inner")
        );
        assert_eq!(
            ViewportState::hit_test((120.0, 80.0), &page, img, 0).as_deref(),
            Some("outer")
        );
        assert_eq!(ViewportState::hit_test((10.0, 10.0), &page, img, 0), None);
    }

    #[test]
    fn rotates_bitmap_and_bbox_hit_test_across_all_quarter_turns() {
        let rgba: Vec<u8> = (0u8..6).flat_map(|i| [i, i + 10, i + 20, 255]).collect();
        let bm = Bitmap::from_rgba(3, 2, rgba).unwrap();
        let r90 = rotate_bitmap_cw(&bm, 90);
        assert_eq!(r90.size(), (2, 3));
        assert_eq!(&r90.rgba()[0..4], &[3, 13, 23, 255]); // (0,1) -> (0,0)
        assert_eq!(&r90.rgba()[4..8], &[0, 10, 20, 255]); // (0,0) -> (1,0)
        let r180 = rotate_bitmap_cw(&r90, 90);
        assert_eq!(r180, rotate_bitmap_cw(&bm, 180));
        let r360 = rotate_bitmap_cw(&rotate_bitmap_cw(&r180, 90), 90);
        assert_eq!(r360, bm);

        let page = SnapshotPage {
            page: 1,
            width_mpt: 1000.0,
            height_mpt: 2000.0,
            rotation: 0,
            global_modifiers: vec![],
            blocks: vec![block("corner", [0.0, 0.0, 200.0, 400.0])],
        };
        let img = Rect::new(0.0, 0.0, 400.0, 400.0);
        for (rot, pt) in [
            (0u16, (40.0, 40.0)),
            (90, (360.0, 40.0)),
            (180, (360.0, 360.0)),
            (270, (40.0, 360.0)),
        ] {
            let mapped = ViewportState::mpt_to_screen_rotated(
                [0.0, 0.0, 200.0, 400.0],
                1000.0,
                2000.0,
                img,
                rot,
            );
            assert!(mapped.contains(pt.0, pt.1), "rot={rot} rect={mapped:?}");
            assert_eq!(
                ViewportState::hit_test(pt, &page, img, rot).as_deref(),
                Some("corner"),
                "rot={rot}"
            );
        }
    }

    #[test]
    fn zoom_at_keeps_cursor_anchor_stable() {
        let mut vp = ViewportState::default();
        let canvas = Rect::new(0.0, 0.0, 800.0, 600.0);
        let cursor = (420.0, 310.0);
        let before = vp.image_rect(canvas, 1000.0, 1000.0);
        let u = (cursor.0 - before.x) / before.w;
        let v = (cursor.1 - before.y) / before.h;
        vp.zoom_at(canvas, cursor, 1000.0, 1000.0, 2.0);
        let after = vp.image_rect(canvas, 1000.0, 1000.0);
        assert!(((after.x + u * after.w) - cursor.0).abs() < 0.5);
        assert!(((after.y + v * after.h) - cursor.1).abs() < 0.5);
    }
}
