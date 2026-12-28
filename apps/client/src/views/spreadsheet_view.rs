//! Independent left-pane viewer for original spreadsheets (`calamine`) and non-preview files.

use cpui::{Color, Ui};

use crate::api::ReviewDocument;
use crate::spreadsheet::{
    CellKind, MAX_PREVIEW_COLS, MAX_PREVIEW_ROWS, OriginalSheet, col_index_to_excel_letters,
};
use crate::state::{AppState, BackgroundWorker, OfficePreviewMode, WorkerCmd};
use crate::views::pill;

const ROWS_PER_PAGE: usize = 100;
const ROW_NUM_WIDTH: u32 = 52;
const DATA_COL_WIDTH: u32 = 132;

pub fn draw_spreadsheet_original_pane(
    ui: &mut Ui<'_>,
    doc: &ReviewDocument,
    viewer_name: &str,
    state: &mut AppState,
    worker: &BackgroundWorker,
) {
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
            .bg(Color::hex(0x13201B))
            .border(1, Color::hex(0x234A3B))
            .children(|ui| {
                pill(
                    ui,
                    &format!("ОРИГИНАЛ · {fmt_upper}"),
                    Color::hex(0x163829),
                    Color::hex(0x86EFAC),
                );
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
                    .text_color(Color::hex(0xFCA5A5));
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
                if btn.clicked() && !active {
                    state.orig_preview.active_sheet = idx;
                    state.orig_preview.row_page = 0;
                    state.sync_sheet_to_snapshot_page(idx);
                }
            }
        });

        let sheet = &wb.sheets[state.orig_preview.active_sheet];
        let loaded_rows = sheet.rows.len();
        let total_row_pages = loaded_rows.div_ceil(ROWS_PER_PAGE).max(1);
        if state.orig_preview.row_page >= total_row_pages {
            state.orig_preview.row_page = 0;
        }
        let start_idx = state.orig_preview.row_page * ROWS_PER_PAGE;
        let end_idx = (start_idx + ROWS_PER_PAGE).min(loaded_rows);

        // Active sheet summary + row chunk navigation
        ui.flow().w_fill().gap(8).items_center().children(|ui| {
            ui.text(format_args!(
                "Лист «{}»: {}×{} (непустых ячеек: {})",
                sheet.name, sheet.total_rows, sheet.total_cols, sheet.non_empty_cells
            ))
            .text_size(11)
            .muted();
            if sheet.total_rows > MAX_PREVIEW_ROWS || sheet.total_cols > MAX_PREVIEW_COLS {
                ui.text(format_args!(
                    "· показано не более {MAX_PREVIEW_ROWS}×{MAX_PREVIEW_COLS}"
                ))
                .text_size(11)
                .text_color(Color::hex(0xFBBF24));
            }
            ui.spacer();
            if total_row_pages > 1 {
                if ui
                    .button("← Пред.")
                    .small()
                    .disabled(state.orig_preview.row_page == 0)
                    .clicked()
                {
                    state.orig_preview.row_page -= 1;
                }
                ui.text(format_args!(
                    "Строки {}–{} из {loaded_rows}",
                    start_idx + 1,
                    end_idx
                ))
                .text_size(11)
                .muted();
                if ui
                    .button("След. →")
                    .small()
                    .disabled(state.orig_preview.row_page + 1 >= total_row_pages)
                    .clicked()
                {
                    state.orig_preview.row_page += 1;
                }
            }
        });

        draw_excel_grid(ui, state, sheet, start_idx, end_idx);
    });
}

fn draw_excel_grid(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    sheet: &OriginalSheet,
    start_idx: usize,
    end_idx: usize,
) {
    let slice = &sheet.rows[start_idx..end_idx];
    let col_count = slice.iter().map(|r| r.len()).max().unwrap_or(0);
    if slice.is_empty() || col_count == 0 {
        ui.column().fill().center().children(|ui| {
            ui.text("Лист пуст.").muted();
        });
        return;
    }
    let active_hov = state.active_hovered_cell();
    let active_sel = state.orig_preview.selected_cell;
    let mut next_left_hov: Option<(usize, usize)> = None;
    let mut clicked_cell: Option<(usize, usize)> = None;

    ui.scroll()
        .both_axes()
        .fill()
        .bg(Color::hex(0x0E1218))
        .border(1, Color::hex(0x283244))
        .rounded(4)
        .p(4)
        .children(|ui| {
            ui.column().gap(2).children(|ui| {
                // Header row with Excel column letters
                ui.row().gap(2).children(|ui| {
                    ui.row()
                        .w(ROW_NUM_WIDTH)
                        .h(24)
                        .px(4)
                        .items_center()
                        .bg(Color::hex(0x1D2636))
                        .border(1, Color::hex(0x2E3A50))
                        .children(|ui| {
                            ui.text("").text_size(10);
                        });
                    for c in 0..col_count {
                        let label = col_index_to_excel_letters(sheet.start_col as usize + c);
                        ui.row()
                            .w(DATA_COL_WIDTH)
                            .h(24)
                            .px(6)
                            .items_center()
                            .bg(Color::hex(0x1D2636))
                            .border(1, Color::hex(0x2E3A50))
                            .children(|ui| {
                                ui.text(label)
                                    .text_size(11)
                                    .font_semibold()
                                    .text_color(Color::hex(0xCBD5E1));
                            });
                    }
                });

                // Data rows
                for (offset, row) in slice.iter().enumerate() {
                    let excel_row_no = sheet.start_row as usize + start_idx + offset + 1;
                    let row_bg = if offset % 2 == 0 {
                        Color::hex(0x131923)
                    } else {
                        Color::hex(0x161D29)
                    };
                    ui.row().gap(2).children(|ui| {
                        ui.row()
                            .w(ROW_NUM_WIDTH)
                            .px(6)
                            .py(4)
                            .items_center()
                            .bg(Color::hex(0x1A2230))
                            .border(1, Color::hex(0x263042))
                            .children(|ui| {
                                ui.text(format_args!("{excel_row_no}"))
                                    .text_size(10)
                                    .muted();
                            });
                        for c in 0..col_count {
                            let rc = (
                                sheet.start_row as usize + start_idx + offset,
                                sheet.start_col as usize + c,
                            );
                            let is_hov = active_hov == Some(rc);
                            let is_sel = active_sel == Some(rc);
                            let cell = row.get(c);
                            let (txt, color) = match cell {
                                Some(sc) => match sc.kind {
                                    CellKind::Empty => ("", Color::hex(0x475569)),
                                    CellKind::Number => (sc.text.as_str(), Color::hex(0x93C5FD)),
                                    CellKind::Error => (sc.text.as_str(), Color::hex(0xFCA5A5)),
                                    CellKind::Bool => (sc.text.as_str(), Color::hex(0xFCD34D)),
                                    CellKind::DateTime => (sc.text.as_str(), Color::hex(0xA7F3D0)),
                                    CellKind::Text => (sc.text.as_str(), Color::hex(0xE2E8F0)),
                                },
                                None => ("", Color::hex(0x475569)),
                            };
                            let cbg = if is_sel {
                                Color::hex(0x1E3A5F)
                            } else if is_hov {
                                Color::hex(0x163147)
                            } else {
                                row_bg
                            };
                            let cborder = if is_sel {
                                Color::hex(0x3B82F6)
                            } else if is_hov {
                                Color::hex(0x38BDF8)
                            } else {
                                Color::hex(0x222B3B)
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
            });
        });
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
    let snap = &doc.snapshot;
    let total_blocks: usize = snap.pages.iter().map(|p| p.blocks.len()).sum();
    let short_sha: String = snap.source_sha.chars().take(16).collect();
    let fmt_upper = doc.format.to_uppercase();

    ui.column().fill().center().p(24).children(|ui| {
        ui.card().w(480).p(20).gap(12).children(|ui| {
            ui.row().gap(8).items_center().children(|ui| {
                pill(
                    ui,
                    &format!("ОРИГИНАЛ · {fmt_upper}"),
                    Color::hex(0x1E2C42),
                    Color::hex(0x93C5FD),
                );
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
                    .text_color(Color::hex(0xFCA5A5));
            }
        });
    });
}
