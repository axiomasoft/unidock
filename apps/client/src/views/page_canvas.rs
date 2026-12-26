//! Center pane: original document render (150/200/300 DPI), pan/zoom, bbox clicks, open-original.

use cpui::{Color, Corners, Frame, Rect, Sizing, StrokeStyle, Ui};

use crate::state::{AppState, BackgroundWorker, ViewportState, WorkerCmd};
use crate::views::pill;

pub const PAGE_CANVAS_TAG: u32 = 1001;

pub fn draw_page_pane(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    let total_pages = state.total_pages();
    let doc_id = state.selected_doc_id.clone();
    let has_original = state.active_doc.as_ref().is_some_and(|d| d.has_original);
    let is_visual = state
        .active_doc
        .as_ref()
        .is_some_and(|d| d.is_visual && d.has_original);

    ui.column().fill().bg(t.background).children(|ui| {
        // Toolbar
        ui.flow()
            .w_fill()
            .px(8)
            .py(6)
            .gap(5)
            .items_center()
            .bg(t.surface)
            .border(1, t.border)
            .children(|ui| {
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

                ui.vertical_separator();
                for dpi in [150u16, 200, 300] {
                    let active = state.render_dpi == dpi;
                    let mut b = ui.button(format_args!("{dpi} DPI")).small();
                    b = if active { b.primary() } else { b.ghost() };
                    if b.clicked() && !active {
                        state.render_dpi = dpi;
                        if is_visual && let Some(id) = doc_id.clone() {
                            state.render_loading = true;
                            worker.send(WorkerCmd::RenderPage {
                                doc_id: id,
                                page_no: state.page_no,
                                dpi,
                            });
                        }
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
                let ov_label = if state.viewport.show_overlays {
                    "BBox: ВКЛ"
                } else {
                    "BBox: ВЫКЛ"
                };
                if ui.button(ov_label).small().outline().clicked() {
                    state.viewport.show_overlays = !state.viewport.show_overlays;
                    state.viewport.bump();
                }
                ui.vertical_separator();
                let open_lbl = if state.opening_original {
                    "Открываем..."
                } else {
                    "Открыть оригинал"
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
                if let Some(id) = state
                    .viewport
                    .hovered_block_id
                    .as_deref()
                    .or(state.viewport.selected_block_id.as_deref())
                {
                    ui.text(id).text_size(11).muted();
                }
            });

        let Some(doc) = state.active_doc.clone() else {
            ui.column().fill().center().children(|ui| {
                ui.text("Выберите документ в списке слева").muted();
            });
            return;
        };

        if !is_visual {
            draw_office_metadata_card(ui, &doc, state, worker);
            return;
        }
        if state.render_loading {
            ui.row()
                .w_fill()
                .px(8)
                .py(4)
                .bg(Color::hex(0x1E2532))
                .children(|ui| {
                    ui.text(format_args!(
                        "Рендеринг страницы {} DPI...",
                        state.render_dpi
                    ))
                    .text_sm()
                    .muted();
                });
        }
        if let Some(err) = state.render_error.as_deref() {
            ui.row()
                .w_fill()
                .px(8)
                .py(4)
                .bg(Color::hex(0x3B1820))
                .children(|ui| {
                    ui.text(format_args!("Ошибка рендера: {err}"))
                        .text_sm()
                        .text_color(Color::hex(0xFCA5A5));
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

fn draw_office_metadata_card(
    ui: &mut Ui<'_>,
    doc: &crate::api::ReviewDocument,
    state: &mut AppState,
    worker: &BackgroundWorker,
) {
    let snap = &doc.snapshot;
    let total_blocks: usize = snap.pages.iter().map(|p| p.blocks.len()).sum();
    let short_sha: String = snap.source_sha.chars().take(16).collect();
    ui.column().fill().center().p(24).children(|ui| {
        ui.card().w(440).p(20).gap(10).children(|ui| {
            ui.row().w_fill().items_center().gap(8).children(|ui| {
                pill(
                    ui,
                    &doc.format.to_uppercase(),
                    Color::hex(0x1E2532),
                    Color::hex(0x93C5FD),
                );
                ui.heading(&doc.doc_id).text_size(16);
            });
            ui.text("Нативный документ (без растрового предпросмотра)")
                .text_sm()
                .muted();
            ui.separator();
            ui.text(format_args!("Группа: {}", doc.group)).text_sm();
            ui.text(format_args!("Семейство (family_id): {}", snap.family_id))
                .text_sm();
            ui.text(format_args!("Когорта: {}", snap.cohort)).text_sm();
            ui.text(format_args!(
                "Листов / страниц: {} · Блоков: {total_blocks}",
                snap.pages.len()
            ))
            .text_sm();
            ui.text(format_args!(
                "Источник: {} ({})",
                snap.provenance.generator,
                snap.provenance.model.as_deref().unwrap_or("-")
            ))
            .text_sm()
            .muted();
            ui.text(format_args!("SHA-256: {short_sha}…"))
                .text_size(11)
                .mono()
                .muted();
            ui.separator();
            ui.text(
                "Откройте исходный файл в системном приложении Linux (LibreOffice / текстовый редактор), чтобы свериться 1-в-1, затем проверьте таблицы и блоки справа.",
            )
            .text_size(12)
            .muted();
            if ui
                .button("Открыть оригинал")
                .primary()
                .disabled(!doc.has_original || state.opening_original)
                .clicked()
            {
                state.request_open_original(worker);
            }
        });
    });
}

fn handle_canvas_input(
    ui: &Ui<'_>,
    resp: &cpui::Response,
    canvas_rect: Rect,
    state: &mut AppState,
) {
    let Some(bm_size) = state.page_bitmap.as_ref().map(|b| b.size()) else {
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
    let hit = if inside && state.viewport.show_overlays {
        pointer.and_then(|p| {
            state
                .active_page()
                .and_then(|pg| ViewportState::hit_test(p, pg, img_rect))
        })
    } else {
        None
    };

    if hit != state.viewport.hovered_block_id {
        state.viewport.hovered_block_id = hit.clone();
        state.viewport.bump();
    }

    if resp.clicked()
        && let Some(id) = hit
    {
        state.select_block_by_id(&id);
    }
}

pub fn paint_page_canvas(state: &AppState, frame: &mut Frame<'_>, rect: Rect) {
    frame.rect(rect, Color::hex(0x0E1117));
    let Some(bm) = state.page_bitmap.as_ref() else {
        return;
    };
    let (bw, bh) = bm.size();
    let img_rect = state.viewport.image_rect(rect, bw as f32, bh as f32);
    frame.rect_clipped(img_rect, Corners::all(2.0), Color::hex(0xFFFFFF), rect);
    frame.pixels_scaled(img_rect, bw, bh, bm.rgba(), rect);

    if !state.viewport.show_overlays {
        return;
    }
    let Some(page) = state.active_page() else {
        return;
    };
    let sel = state.viewport.selected_block_id.as_deref();
    let hov = state.viewport.hovered_block_id.as_deref();

    for blk in &page.blocks {
        let box_rect =
            ViewportState::mpt_to_screen(blk.bbox, page.width_mpt, page.height_mpt, img_rect);
        let is_sel = sel == Some(blk.block_id.as_str());
        let is_hov = hov == Some(blk.block_id.as_str());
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
            0.18
        } else {
            0.07
        };
        let width = if is_sel {
            2.5
        } else if is_hov {
            2.0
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
