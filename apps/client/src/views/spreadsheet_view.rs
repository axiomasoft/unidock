//! Independent left-pane viewer for original spreadsheets (`calamine`) and non-preview files.

use cpui::Ui;

use crate::api::ReviewDocument;
use crate::spreadsheet::{
    CellKind, MAX_PREVIEW_COLS, MAX_PREVIEW_ROWS, OriginalSheet, col_index_to_excel_letters,
};
use crate::state::{AppState, BackgroundWorker, OfficePreviewMode, WorkerCmd};
use crate::views::palette::studio_palette;
use crate::views::pill;
use crate::views::table_grid_helpers::{
    WINDOW_EST_ROW_H, collect_sheet_hidden_filters, compute_visible_row_window,
    filter_sheet_indices,
};

const COLS_PER_PAGE: usize = 24;
const ROW_NUM_WIDTH: u32 = 52;
const DATA_COL_WIDTH: u32 = 132;

pub fn draw_spreadsheet_original_pane(
    ui: &mut Ui<'_>,
    doc: &ReviewDocument,
    viewer_name: &str,
    state: &mut AppState,
    worker: &BackgroundWorker,
) {
    let p = studio_palette(ui.theme());
    let short_sha: String = doc.snapshot.source_sha.chars().take(16).collect();
    let fmt_upper = doc.format.to_uppercase();

    ui.column().fill().p(12).gap(10).children(|ui| {
        ui.flow()
            .w_fill()
            .px(12)
            .py(8)
            .gap(8)
            .items_center()
            .rounded(6)
            .bg(p.orig_banner_bg)
            .border(1, p.orig_banner_border)
            .children(|ui| {
                pill(ui, &format!("ОРИГИНАЛ · {fmt_upper}"), p.ok_bg, p.ok_fg);
                ui.text(format_args!(
                    "Прямое чтение исходного файла (calamine) · SHA: {short_sha}…"
                ))
                .text_size(12)
                .muted();
            });

        if state.orig_preview.workbook_loading {
            ui.column().fill().center().gap(8).children(|ui| {
                ui.text("Читаем исходную книгу Excel/ODS…").muted();
            });
            return;
        }

        if let Some(err) = state.orig_preview.workbook_error.clone() {
            ui.card().w_fill().p(14).gap(8).children(|ui| {
                ui.text("Не удалось разобрать исходную таблицу")
                    .font_semibold()
                    .text_color(p.err_fg);
                ui.text(&err).text_size(12).muted();
                ui.flow().gap(8).children(|ui| {
                    if ui.button("Повторить").small().outline().clicked() {
                        state.orig_preview.workbook_loading = true;
                        state.orig_preview.workbook_error = None;
                        worker.send(WorkerCmd::LoadOriginalWorkbook {
                            doc_id: doc.doc_id.clone(),
                            format_ext: doc.format.clone(),
                        });
                    }
                    if ui
                        .button("Открыть печатный вид")
                        .small()
                        .primary()
                        .clicked()
                    {
                        state.switch_office_preview_mode(
                            OfficePreviewMode::LibreOfficePrint,
                            worker,
                        );
                    }
                    if ui
                        .button(format!("Открыть в {viewer_name}"))
                        .small()
                        .outline()
                        .disabled(!doc.has_original || state.opening_original)
                        .clicked()
                    {
                        state.request_open_original(worker);
                    }
                });
            });
            return;
        }

        let Some(wb) = state.orig_preview.workbook.clone() else {
            ui.column().fill().center().gap(8).children(|ui| {
                ui.text("Книга ещё не загружена.").muted();
                if ui.button("Загрузить оригинал").small().primary().clicked() {
                    state.orig_preview.workbook_loading = true;
                    worker.send(WorkerCmd::LoadOriginalWorkbook {
                        doc_id: doc.doc_id.clone(),
                        format_ext: doc.format.clone(),
                    });
                }
            });
            return;
        };

        if wb.sheets.is_empty() {
            ui.column().fill().center().children(|ui| {
                ui.text("В исходном файле нет листов.").muted();
            });
            return;
        }

        if state.orig_preview.active_sheet >= wb.sheets.len() {
            state.orig_preview.active_sheet = 0;
        }

        // Original sheet tabs
        ui.flow().w_fill().gap(4).items_center().children(|ui| {
            for (idx, sheet) in wb.sheets.iter().enumerate() {
                let active = idx == state.orig_preview.active_sheet;
                let mut btn = ui.button(&sheet.name).small();
                btn = if active { btn.primary() } else { btn.outline() };
                if btn.clicked() && !active && !state.block_dirty_transition() {
                    state.orig_preview.active_sheet = idx;
                    state.orig_preview.sheet_scroll_y = 0.0;
                    state.orig_preview.sheet_col_page = 0;
                    state.sync_sheet_to_snapshot_page(idx);
                }
            }
        });

        let sheet = &wb.sheets[state.orig_preview.active_sheet];
        let (hid_ranges, hid_cols) = state
            .active_page()
            .and_then(|pg| pg.blocks.iter().find_map(|b| b.table.as_ref()))
            .map(collect_sheet_hidden_filters)
            .unwrap_or_default();
        let has_hidden_filter = !hid_ranges.is_empty() || !hid_cols.is_empty();
        let filter_active = has_hidden_filter && !state.orig_preview.show_hidden_in_sheet;
        let (vis_row_idxs, vis_col_idxs) =
            filter_sheet_indices(sheet, &hid_ranges, &hid_cols, filter_active);
        let (start_idx, end_idx, top_spacer, bottom_spacer) = compute_visible_row_window(
            vis_row_idxs.len(),
            state.orig_preview.sheet_scroll_y,
            520.0,
        );
        let total_col_pages = vis_col_idxs.len().div_ceil(COLS_PER_PAGE).max(1);
        if state.orig_preview.sheet_col_page >= total_col_pages {
            state.orig_preview.sheet_col_page = 0;
        }
        let col_start = state.orig_preview.sheet_col_page * COLS_PER_PAGE;
        let col_end = (col_start + COLS_PER_PAGE).min(vis_col_idxs.len());
        let page_col_idxs = &vis_col_idxs[col_start..col_end];
        let page_row_idxs = &vis_row_idxs[start_idx..end_idx];

        // Active sheet summary + hidden toggle + column chunk navigation
        ui.flow().w_fill().gap(8).items_center().children(|ui| {
            ui.text(format_args!(
                "Лист «{}»: {}×{} (непустых ячеек: {})",
                sheet.name, sheet.total_rows, sheet.total_cols, sheet.non_empty_cells
            ))
            .text_size(11)
            .muted();
            if has_hidden_filter {
                let lbl = if state.orig_preview.show_hidden_in_sheet {
                    "Скрытые: ВКЛ"
                } else {
                    "Скрытые: ВЫКЛ"
                };
                if ui.button(lbl).small().outline().clicked() {
                    state.orig_preview.show_hidden_in_sheet =
                        !state.orig_preview.show_hidden_in_sheet;
                    state.orig_preview.sheet_scroll_y = 0.0;
                    state.orig_preview.sheet_col_page = 0;
                }
            }
            if sheet.total_rows > MAX_PREVIEW_ROWS || sheet.total_cols > MAX_PREVIEW_COLS {
                ui.text(format_args!(
                    "· показано не более {MAX_PREVIEW_ROWS}×{MAX_PREVIEW_COLS}"
                ))
                .text_size(11)
                .text_color(p.warn_fg);
            }
            ui.spacer();
            if total_col_pages > 1 {
                let c_lo = col_index_to_excel_letters(
                    sheet.start_col as usize + page_col_idxs.first().copied().unwrap_or(0),
                );
                let c_hi = col_index_to_excel_letters(
                    sheet.start_col as usize + page_col_idxs.last().copied().unwrap_or(0),
                );
                if ui
                    .button("←")
                    .small()
                    .disabled(state.orig_preview.sheet_col_page == 0)
                    .clicked()
                {
                    state.orig_preview.sheet_col_page -= 1;
                }
                ui.text(format_args!(
                    "Столбцы {c_lo}–{c_hi} из {}",
                    vis_col_idxs.len()
                ))
                .text_size(11)
                .muted();
                if ui
                    .button("→")
                    .small()
                    .disabled(state.orig_preview.sheet_col_page + 1 >= total_col_pages)
                    .clicked()
                {
                    state.orig_preview.sheet_col_page += 1;
                }
            }
        });

        if let Some(err) = sheet.error.as_deref() {
            ui.card().w_fill().p(14).gap(8).children(|ui| {
                ui.text(format_args!("Не удалось прочитать лист «{}»", sheet.name))
                    .font_semibold()
                    .text_color(p.err_fg);
                ui.text(err).text_size(12).muted();
                ui.flow().gap(8).children(|ui| {
                    if ui
                        .button("Открыть печатный вид")
                        .small()
                        .primary()
                        .clicked()
                    {
                        state.switch_office_preview_mode(
                            OfficePreviewMode::LibreOfficePrint,
                            worker,
                        );
                    }
                    if ui
                        .button(format!("Открыть в {viewer_name}"))
                        .small()
                        .outline()
                        .disabled(!doc.has_original || state.opening_original)
                        .clicked()
                    {
                        state.request_open_original(worker);
                    }
                });
            });
            return;
        }

        draw_excel_grid(
            ui,
            state,
            sheet,
            page_row_idxs,
            page_col_idxs,
            top_spacer,
            bottom_spacer,
        );
    });
}

#[allow(clippy::too_many_arguments)]
fn draw_excel_grid(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    sheet: &OriginalSheet,
    page_row_idxs: &[usize],
    page_col_idxs: &[usize],
    top_spacer: f32,
    bottom_spacer: f32,
) {
    if page_row_idxs.is_empty() || page_col_idxs.is_empty() {
        ui.column().fill().center().children(|ui| {
            ui.text("Лист пуст.").muted();
        });
        return;
    }
    let p = studio_palette(ui.theme());
    let active_hov = state.active_hovered_cell();
    let active_sel = state.orig_preview.selected_cell;
    let mut next_left_hov: Option<(usize, usize)> = None;
    let mut clicked_cell: Option<(usize, usize)> = None;

    let (_, scroll_resp) = ui
        .scroll()
        .both_axes()
        .fill()
        .bg(p.grid_bg)
        .border(1, p.grid_border)
        .rounded(4)
        .p(4)
        .children_with_response(|ui| {
            ui.column().gap(2).children(|ui| {
                ui.row().gap(2).children(|ui| {
                    ui.row()
                        .w(ROW_NUM_WIDTH)
                        .h(24)
                        .px(4)
                        .items_center()
                        .bg(p.grid_hdr_bg)
                        .border(1, p.grid_hdr_border)
                        .children(|ui| {
                            ui.text("").text_size(10);
                        });
                    for &c in page_col_idxs {
                        let label = col_index_to_excel_letters(sheet.start_col as usize + c);
                        ui.row()
                            .w(DATA_COL_WIDTH)
                            .h(24)
                            .px(6)
                            .items_center()
                            .bg(p.grid_hdr_bg)
                            .border(1, p.grid_hdr_border)
                            .children(|ui| {
                                ui.text(label)
                                    .text_size(11)
                                    .font_semibold()
                                    .text_color(p.grid_hdr_fg);
                            });
                    }
                });
                if top_spacer > 0.0 {
                    ui.row().h(top_spacer.round() as u32).children(|_| {});
                }
                for (offset, &r_idx) in page_row_idxs.iter().enumerate() {
                    let row = &sheet.rows[r_idx];
                    let excel_row_no = sheet.start_row as usize + r_idx + 1;
                    let row_bg = if offset % 2 == 0 {
                        p.zebra_even_bg
                    } else {
                        p.zebra_odd_bg
                    };
                    ui.row().gap(2).children(|ui| {
                        ui.row()
                            .w(ROW_NUM_WIDTH)
                            .px(6)
                            .py(4)
                            .items_center()
                            .bg(p.gutter_bg)
                            .border(1, p.gutter_border)
                            .children(|ui| {
                                ui.text(format_args!("{excel_row_no}"))
                                    .text_size(10)
                                    .muted();
                            });
                        for &c in page_col_idxs {
                            let rc = (
                                sheet.start_row as usize + r_idx,
                                sheet.start_col as usize + c,
                            );
                            let is_hov = active_hov == Some(rc);
                            let is_sel = active_sel == Some(rc);
                            let cell = row.get(c);
                            let (txt, color) = match cell {
                                Some(sc) => match sc.kind {
                                    CellKind::Empty => ("", p.empty_fg),
                                    CellKind::Number => (sc.text.as_str(), p.num_fg),
                                    CellKind::Error => (sc.text.as_str(), p.err_fg),
                                    CellKind::Bool => (sc.text.as_str(), p.bool_fg),
                                    CellKind::DateTime => (sc.text.as_str(), p.date_fg),
                                    CellKind::Text => (sc.text.as_str(), p.text_fg),
                                },
                                None => ("", p.empty_fg),
                            };
                            let cbg = if is_sel {
                                p.cell_sel_bg
                            } else if is_hov {
                                p.cell_hov_bg
                            } else {
                                row_bg
                            };
                            let cborder = if is_sel {
                                p.card_selected_border
                            } else if is_hov {
                                p.card_hover_border
                            } else {
                                p.card_border
                            };
                            let (_, cresp) = ui
                                .row()
                                .w(DATA_COL_WIDTH)
                                .px(6)
                                .py(4)
                                .bg(cbg)
                                .border(1, cborder)
                                .children_with_response(|ui| {
                                    if txt.is_empty() {
                                        ui.text(" ").text_size(11);
                                    } else {
                                        ui.text(txt).text_size(11).text_color(color).selectable();
                                    }
                                });
                            if cresp.hovered() {
                                next_left_hov = Some(rc);
                            }
                            if cresp.clicked() {
                                clicked_cell = Some(rc);
                            }
                        }
                    });
                }
                if bottom_spacer > 0.0 {
                    ui.row().h(bottom_spacer.round() as u32).children(|_| {});
                }
            });
        });
    if let Some(m) = ui.scroll_metrics(&scroll_resp) {
        state.orig_preview.sheet_scroll_y = m.offset;
    }
    if let Some(target_row) = state.orig_preview.pending_sheet_scroll_row.take() {
        let target_y = target_row as f32 * WINDOW_EST_ROW_H;
        ui.set_scroll_offset(&scroll_resp, target_y);
        state.orig_preview.sheet_scroll_y = target_y;
    }
    state.orig_preview.left_hovered_cell = next_left_hov;
    if let Some((r, c)) = clicked_cell {
        state.select_matching_snapshot_cell(r, c);
    }
}

pub fn draw_non_preview_original_pane(
    ui: &mut Ui<'_>,
    doc: &ReviewDocument,
    viewer_name: &str,
    state: &mut AppState,
    worker: &BackgroundWorker,
) {
    let p = studio_palette(ui.theme());
    let snap = &doc.snapshot;
    let total_blocks: usize = snap.pages.iter().map(|p| p.blocks.len()).sum();
    let short_sha: String = snap.source_sha.chars().take(16).collect();
    let fmt_upper = doc.format.to_uppercase();

    ui.column().fill().center().p(24).children(|ui| {
        ui.card().w(480).p(20).gap(12).children(|ui| {
            ui.row().gap(8).items_center().children(|ui| {
                pill(ui, &format!("ОРИГИНАЛ · {fmt_upper}"), p.info_bg, p.info_fg);
                ui.text(format_args!("SHA: {short_sha}…"))
                    .text_size(11)
                    .muted();
            });
            ui.heading(&doc.doc_id).text_size(16);
            ui.text(format_args!(
                "Формат {fmt_upper} не поддерживается для встроенного рендера оригинала. Чтобы не дублировать результат разбора из правой панели, откройте исходный файл во внешнем приложении."
            ))
            .text_size(12)
            .muted();
            ui.text(format_args!(
                "В снапшоте справа: частей/листов — {}, извлечённых блоков — {total_blocks}.",
                snap.pages.len()
            ))
            .text_size(11)
            .muted();
            ui.row().gap(8).children(|ui| {
                let lbl = if state.opening_original {
                    "Открываем…".to_string()
                } else {
                    format!("Открыть оригинал в {viewer_name}")
                };
                if ui
                    .button(lbl)
                    .primary()
                    .disabled(!doc.has_original || state.opening_original)
                    .clicked()
                {
                    state.request_open_original(worker);
                }
            });
            if !doc.has_original {
                ui.text("Оригинальный файл отсутствует на сервере.")
                    .text_size(11)
                    .text_color(p.err_fg);
            }
        });
    });
}
