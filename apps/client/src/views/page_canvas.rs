//! Center pane: original document render (150/200/300 DPI), pan/zoom, bbox clicks, open-original.

use cpui::{Color, Corners, Frame, Rect, Sizing, StrokeStyle, Ui};

use crate::original_opener::preferred_viewer_label;
use crate::state::{
    AppState, BackgroundWorker, OfficePreviewMode, ViewportState, is_calamine_spreadsheet_doc,
};
use crate::views::palette::studio_palette;
use crate::views::spreadsheet_view::{
    draw_non_preview_original_pane, draw_spreadsheet_original_pane,
};
use crate::views::text_preview::{draw_text_original_pane, is_plain_text_previewable};

pub const PAGE_CANVAS_TAG: u32 = 1001;

pub fn draw_page_pane(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    let total_pages = state.total_pages();
    let has_original = state.active_doc.as_ref().is_some_and(|d| d.has_original);
    let is_visual_doc = state
        .active_doc
        .as_ref()
        .is_some_and(|d| d.is_visual && d.has_original);
    let doc_format = state
        .active_doc
        .as_ref()
        .map(|d| d.format.clone())
        .unwrap_or_default();
    let is_spreadsheet = has_original
        && !is_visual_doc
        && state
            .active_doc
            .as_ref()
            .is_some_and(is_calamine_spreadsheet_doc);
    let is_lo_print = state.is_libreoffice_print_active();
    let uses_canvas = state.uses_visual_canvas();
    let viewer_name = preferred_viewer_label(&doc_format);

    ui.column().fill().bg(t.background).children(|ui| {
        // Toolbar
        ui.flow()
            .w_fill()
            .px(10)
            .py(7)
            .gap(6)
            .items_center()
            .bg(t.surface)
            .border(1, t.border)
            .children(|ui| {
                if is_spreadsheet {
                    let mut mode = state.orig_preview.office_mode;
                    ui.segmented(&mut mode).small().children(|g| {
                        g.item(OfficePreviewMode::SpreadsheetGrid, "Сетка оригинала");
                        g.item(OfficePreviewMode::LibreOfficePrint, "Печатный вид");
                    });
                    if mode != state.orig_preview.office_mode {
                        state.switch_office_preview_mode(mode, worker);
                    }
                }

                if is_visual_doc {
                    if ui
                        .button("←")
                        .small()
                        .disabled(state.page_no <= 1)
                        .clicked()
                    {
                        state.change_page(-1, worker);
                    }
                    ui.text(format_args!(
                        "Стр. {} / {}",
                        if total_pages == 0 { 0 } else { state.page_no },
                        total_pages
                    ))
                    .text_sm();
                    if ui
                        .button("→")
                        .small()
                        .disabled(state.page_no >= total_pages)
                        .clicked()
                    {
                        state.change_page(1, worker);
                    }
                } else if is_lo_print {
                    if is_spreadsheet {
                        ui.vertical_separator();
                    }
                    let print_no = state.orig_preview.print_page_no;
                    let max_pages = state.orig_preview.print_total_pages;
                    let total_lbl = max_pages
                        .map(|n| n.to_string())
                        .unwrap_or_else(|| "…".into());
                    if ui.button("←").small().disabled(print_no <= 1).clicked() {
                        state.change_print_page(-1, worker);
                    }
                    ui.text(format_args!("Стр. печати {print_no} / {total_lbl}"))
                        .text_sm();
                    if ui
                        .button("→")
                        .small()
                        .disabled(max_pages.is_none_or(|n| print_no >= n))
                        .clicked()
                    {
                        state.change_print_page(1, worker);
                    }
                }

                if uses_canvas {
                    ui.vertical_separator();
                    for dpi in [150u16, 200, 300] {
                        let active = state.render_dpi == dpi;
                        let mut b = ui.button(format_args!("{dpi} DPI")).small();
                        b = if active { b.primary() } else { b.ghost() };
                        if b.clicked() && !active {
                            state.render_dpi = dpi;
                            state.request_current_visual_render(worker);
                        }
                    }

                    ui.vertical_separator();
                    if ui.button("−").small().clicked() {
                        state.zoom_step(0.8);
                    }
                    if ui.button("По окну").small().clicked() {
                        state.viewport.reset_fit();
                    }
                    if ui.button("100%").small().clicked() {
                        state.viewport.set_actual_size();
                    }
                    if ui.button("+").small().clicked() {
                        state.zoom_step(1.25);
                    }
                    ui.vertical_separator();
                    if ui
                        .button("↺")
                        .small()
                        .tooltip("Повернуть влево 90° (Shift+R)")
                        .clicked()
                    {
                        state.rotate_view(-90);
                    }
                    if ui
                        .button("↻")
                        .small()
                        .tooltip("Повернуть вправо 90° (R)")
                        .clicked()
                    {
                        state.rotate_view(90);
                    }
                    if state.viewport.rotation_cw != 0
                        && ui
                            .button(format_args!("{}°", state.viewport.rotation_cw))
                            .small()
                            .outline()
                            .tooltip("Сбросить поворот (0°)")
                            .clicked()
                    {
                        state.reset_rotation();
                    }
                    if state.has_canvas_overlays() {
                        let ov_label = if state.viewport.show_overlays {
                            "Рамки: ВКЛ"
                        } else {
                            "Рамки: ВЫКЛ"
                        };
                        if ui.button(ov_label).small().outline().clicked() {
                            state.viewport.show_overlays = !state.viewport.show_overlays;
                            state.viewport.bump();
                        }
                    }
                }
                ui.spacer();
                let open_lbl = if state.opening_original {
                    "Открываем...".to_string()
                } else {
                    format!("Открыть в {viewer_name}")
                };
                if ui
                    .button(open_lbl)
                    .small()
                    .primary()
                    .disabled(!has_original || state.opening_original)
                    .clicked()
                {
                    state.request_open_original(worker);
                }
            });

        let Some(doc) = state.active_doc.clone() else {
            ui.column().fill().center().children(|ui| {
                ui.text(if state.doc_loading {
                    "Загрузка документа..."
                } else {
                    "Документ не выбран"
                })
                .muted();
            });
            return;
        };

        if !uses_canvas {
            if is_spreadsheet {
                draw_spreadsheet_original_pane(ui, &doc, &viewer_name, state, worker);
            } else if doc.has_original && is_plain_text_previewable(&doc.format) {
                draw_text_original_pane(ui, &doc, &viewer_name, state, worker);
            } else {
                draw_non_preview_original_pane(ui, &doc, &viewer_name, state, worker);
            }
            return;
        }
        if state.render_loading {
            let msg = if is_lo_print {
                format!(
                    "Конвертация через LibreOffice и рендер {} DPI...",
                    state.render_dpi
                )
            } else {
                format!("Рендеринг страницы {} DPI...", state.render_dpi)
            };
            let p = studio_palette(ui.theme());
            ui.row()
                .w_fill()
                .px(8)
                .py(4)
                .bg(p.bar_sub_bg)
                .children(|ui| {
                    ui.text(msg).text_sm().muted();
                });
        }
        if let Some(err) = state.render_error.as_deref() {
            let p = studio_palette(ui.theme());
            ui.row().w_fill().px(8).py(4).bg(p.err_bg).children(|ui| {
                ui.text(format_args!("Ошибка рендера: {err}"))
                    .text_sm()
                    .text_color(p.err_fg);
            });
        }

        let resp = ui
            .custom_area(PAGE_CANVAS_TAG, Sizing::FILL, Sizing::FILL)
            .opaque()
            .revision(state.viewport.revision)
            .track_pointer()
            .response();
        let canvas_rect = resp.rect();
        state.viewport.last_canvas_rect = Some(canvas_rect);

        handle_canvas_input(ui, &resp, canvas_rect, state);
    });
}

fn handle_canvas_input(
    ui: &Ui<'_>,
    resp: &cpui::Response,
    canvas_rect: Rect,
    state: &mut AppState,
) {
    let Some(bm_size) = state.display_bitmap().map(|b| b.size()) else {
        return;
    };
    let (img_w, img_h) = (bm_size.0 as f32, bm_size.1 as f32);
    let input = ui.input();
    let pointer = input.pointer;
    let inside = pointer.is_some_and(|(x, y)| canvas_rect.contains(x, y));

    if inside
        && input.scroll.abs() > 0.01
        && let Some(cursor) = pointer
    {
        let factor = if input.scroll < 0.0 { 1.15 } else { 1.0 / 1.15 };
        state
            .viewport
            .zoom_at(canvas_rect, cursor, img_w, img_h, factor);
    }

    if inside
        && input.pressed
        && let Some(p) = pointer
    {
        state.viewport.dragging = true;
        state.viewport.drag_origin = p;
        state.viewport.pan_origin = (state.viewport.pan_x, state.viewport.pan_y);
    }
    if state.viewport.dragging {
        if input.down
            && let Some(p) = pointer
        {
            let dx = p.0 - state.viewport.drag_origin.0;
            let dy = p.1 - state.viewport.drag_origin.1;
            if dx.abs() > 1.0 || dy.abs() > 1.0 {
                state.viewport.pan_x = state.viewport.pan_origin.0 + dx;
                state.viewport.pan_y = state.viewport.pan_origin.1 + dy;
                state.viewport.bump();
            }
        } else {
            state.viewport.dragging = false;
        }
    }

    let img_rect = state.viewport.image_rect(canvas_rect, img_w, img_h);
    let rot = state.viewport.rotation_cw;
    let active_ov = if state.viewport.show_overlays {
        state.active_canvas_overlays()
    } else {
        None
    };
    let hit = if inside {
        pointer.and_then(|p| {
            let (pw, ph, boxes) = active_ov.as_ref()?;
            ViewportState::hit_test_boxes(p, boxes, *pw, *ph, img_rect, rot)
        })
    } else {
        None
    };

    let hit_id = hit.as_ref().map(|b| b.block_id.clone());
    let hit_row = hit
        .as_ref()
        .and_then(|b| b.row.map(|r| (b.block_id.clone(), r)));
    if hit_id != state.viewport.hovered_block_id || hit_row != state.viewport.hovered_row {
        state.viewport.hovered_block_id = hit_id;
        state.viewport.hovered_row = hit_row;
        state.viewport.bump();
    }

    if resp.clicked()
        && let Some(bx) = hit
        && !state.block_dirty_transition()
    {
        if bx.snapshot_page >= 1 && bx.snapshot_page != state.page_no {
            state.block_edit = None;
            state.cell_edit = None;
            state.page_no = bx.snapshot_page;
        }
        state.viewport.selected_row = bx.row.map(|r| (bx.block_id.clone(), r));
        state.select_block_by_id(&bx.block_id);
        state.viewport.scroll_to_block_id = Some(bx.block_id);
    }
}

pub fn paint_page_canvas(state: &AppState, frame: &mut Frame<'_>, rect: Rect) {
    let backdrop = if state.settings.theme == crate::settings::ThemePreference::Light {
        Color::hex(0xE2E8F0)
    } else {
        Color::hex(0x0E1117)
    };
    frame.rect(rect, backdrop);
    let Some(bm) = state.display_bitmap() else {
        return;
    };
    let (bw, bh) = bm.size();
    let img_rect = state.viewport.image_rect(rect, bw as f32, bh as f32);
    frame.rect_clipped(img_rect, Corners::all(2.0), Color::hex(0xFFFFFF), rect);
    frame.pixels_scaled(img_rect, bw, bh, bm.rgba(), rect);

    if !state.viewport.show_overlays {
        return;
    }
    let Some((page_w_mpt, page_h_mpt, boxes)) = state.active_canvas_overlays() else {
        return;
    };
    let sel = state.viewport.selected_block_id.as_deref();
    let sel_row = state.viewport.selected_row.as_ref();
    let hov = state.viewport.hovered_block_id.as_deref();
    let hov_row = state.viewport.hovered_row.as_ref();
    let ins_hov = state.viewport.inspector_hovered_block_id.as_deref();
    let ins_hov_row = state.viewport.inspector_hovered_row.as_ref();
    let rot = state.viewport.rotation_cw;

    for blk in &boxes {
        let box_rect =
            ViewportState::mpt_to_screen_rotated(blk.bbox, page_w_mpt, page_h_mpt, img_rect, rot);
        let is_sel = match blk.row {
            Some(r) => {
                sel_row.is_some_and(|(id, rr)| id == &blk.block_id && *rr == r)
                    || (sel_row.is_none() && sel == Some(blk.block_id.as_str()))
            }
            None => sel == Some(blk.block_id.as_str()),
        };
        let is_hov = match blk.row {
            Some(r) => {
                hov_row.is_some_and(|(id, rr)| id == &blk.block_id && *rr == r)
                    || ins_hov_row.is_some_and(|(id, rr)| id == &blk.block_id && *rr == r)
                    || (hov_row.is_none()
                        && ins_hov_row.is_none()
                        && (hov == Some(blk.block_id.as_str())
                            || ins_hov == Some(blk.block_id.as_str())))
            }
            None => hov == Some(blk.block_id.as_str()) || ins_hov == Some(blk.block_id.as_str()),
        };
        let base_color = if blk.value_state.as_deref() == Some("gap") {
            Color::hex(0xFB7185)
        } else if blk.criticality == "critical" {
            Color::hex(0xF59E0B)
        } else if blk.role == "table" {
            Color::hex(0x38BDF8)
        } else if blk.role == "stamp" || blk.role == "signature" {
            Color::hex(0xA78BFA)
        } else {
            Color::hex(0x34D399)
        };
        let fill_alpha = if is_sel {
            0.28
        } else if is_hov {
            0.22
        } else {
            0.07
        };
        let width = if is_sel {
            2.5
        } else if is_hov {
            2.2
        } else {
            1.0
        };
        frame.rect_clipped(
            box_rect,
            Corners::all(1.0),
            base_color.alpha(fill_alpha),
            rect,
        );
        let style = StrokeStyle::new(width);
        frame.stroke_rounded(
            box_rect,
            Corners::all(1.0),
            style,
            base_color.alpha(0.95),
            rect,
        );
    }
}
