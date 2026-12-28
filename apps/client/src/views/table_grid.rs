//! Scrollable table grid renderer honoring `rowspan`/`colspan` alignment, row filtering, and exact value states.

use std::collections::BTreeSet;

use cpui::{Color, Ui};

use crate::api::{SnapshotTable, TableCell};
use crate::state::{AppState, BackgroundWorker, InspectorMode};
use crate::views::{pill, value_state_colors, value_state_label_ru};

const CELL_W: usize = 128;
const CELL_GAP: usize = 2;

pub fn draw_table_grid(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    worker: &BackgroundWorker,
    block_id: &str,
    table: &SnapshotTable,
    row_filter: Option<&BTreeSet<usize>>,
) -> Option<usize> {
    let (rows, cols, cells) = (table.rows, table.cols, table.cells.as_slice());
    let max_rows = rows.min(80);
    let max_cols = cols.min(24);
    let mut h_covered: BTreeSet<(usize, usize)> = BTreeSet::new();
    let mut v_covered: BTreeSet<(usize, usize)> = BTreeSet::new();
    for cell in cells {
        let rs = cell.rowspan.max(1);
        let cs = cell.colspan.max(1);
        for rr in cell.row..(cell.row + rs).min(max_rows) {
            for cc in cell.col..(cell.col + cs).min(max_cols) {
                if rr == cell.row && cc > cell.col {
                    h_covered.insert((rr, cc));
                } else if rr > cell.row {
                    v_covered.insert((rr, cc));
                }
            }
        }
    }

    let visible_rows: Vec<usize> = match row_filter {
        Some(allowed) if !allowed.is_empty() => {
            (0..max_rows).filter(|r| allowed.contains(r)).collect()
        }
        _ => (0..max_rows).collect(),
    };
    let mut clicked_cell: Option<TableCell> = None;
    let mut next_right_hov: Option<(usize, usize)> = None;
    let mut hovered_row: Option<usize> = None;
    let active_hov = state.active_hovered_cell();
    let active_sel = state.orig_preview.selected_cell;
    let row_hov_left = state
        .viewport
        .hovered_row
        .as_ref()
        .filter(|(id, _)| id == block_id)
        .map(|(_, r)| *r);
    let row_sel = state
        .viewport
        .selected_row
        .as_ref()
        .filter(|(id, _)| id == block_id)
        .map(|(_, r)| *r);

    let header_txt = match (row_filter, visible_rows.first(), visible_rows.last()) {
        (Some(allowed), Some(first), Some(last)) if !allowed.is_empty() => format!(
            "Стр. печати {}: строки {}–{} из {} (таблица {rows}×{cols}, ячеек: {})",
            state.orig_preview.print_page_no,
            first + 1,
            last + 1,
            rows,
            cells.len()
        ),
        _ => format!(
            "Таблица {rows}×{cols} (ячеек: {}) — прокрутка по обеим осям",
            cells.len()
        ),
    };

    ui.column().w_fill().gap(4).children(|ui| {
        ui.text(header_txt).text_size(11).muted();

        let grid_h = if visible_rows.len() <= 6 { 180 } else { 320 };
        ui.scroll()
            .both_axes()
            .w_fill()
            .h(grid_h)
            .bg(Color::hex(0x10131A))
            .border(1, Color::hex(0x2A3140))
            .rounded(4)
            .p(4)
            .children(|ui| {
                ui.column().gap(CELL_GAP as u32).children(|ui| {
                    for &r in &visible_rows {
                        let is_row_hov = row_hov_left == Some(r);
                        let is_row_sel = row_sel == Some(r);
                        ui.row().gap(CELL_GAP as u32).children(|ui| {
                            for c in 0..max_cols {
                                if h_covered.contains(&(r, c)) {
                                    continue;
                                }
                                if let Some(cell) =
                                    cells.iter().find(|cell| cell.row == r && cell.col == c)
                                {
                                    let rs = cell.rowspan.max(1);
                                    let cs = cell.colspan.max(1);
                                    let is_active = state.cell_edit.as_ref().is_some_and(|e| {
                                        e.block_id == block_id && e.row == r && e.col == c
                                    }) || active_sel == Some((r, c));
                                    let is_hov = active_hov == Some((r, c));
                                    let bg = if is_active {
                                        Color::hex(0x1E3A5F)
                                    } else if is_hov || is_row_hov {
                                        Color::hex(0x163147)
                                    } else if is_row_sel {
                                        Color::hex(0x1B2B45)
                                    } else if cell.critical {
                                        Color::hex(0x2B2113)
                                    } else if r == 0 {
                                        Color::hex(0x222938)
                                    } else {
                                        Color::hex(0x181D26)
                                    };
                                    let border = if is_active || is_row_sel {
                                        Color::hex(0x3B82F6)
                                    } else if is_hov || is_row_hov {
                                        Color::hex(0x38BDF8)
                                    } else {
                                        Color::hex(0x2E3647)
                                    };
                                    let col_w =
                                        (CELL_W * cs + CELL_GAP * cs.saturating_sub(1)).min(800);
                                    let (_, cresp) = ui
                                        .column()
                                        .w(col_w as u32)
                                        .p(4)
                                        .gap(2)
                                        .rounded(3)
                                        .bg(bg)
                                        .border(1, border)
                                        .children_with_response(|ui| {
                                            if rs > 1 || cs > 1 {
                                                ui.text(format_args!("объед. {rs}×{cs}"))
                                                    .text_size(9)
                                                    .text_color(Color::hex(0x7DD3FC));
                                            }
                                            let display = if cell.text.is_empty() {
                                                "\"\""
                                            } else {
                                                cell.text.as_str()
                                            };
                                            if r == 0 {
                                                ui.text(display).text_size(11).font_semibold();
                                            } else {
                                                ui.text(display).text_size(11);
                                            }
                                            if let Some(vs) = cell.value_state.as_deref()
                                                && vs != "present"
                                            {
                                                let (vbg, vfg) = value_state_colors(vs);
                                                pill(ui, value_state_label_ru(vs), vbg, vfg);
                                            }
                                        });
                                    if cresp.hovered() {
                                        next_right_hov = Some((r, c));
                                        hovered_row = Some(r);
                                    }
                                    if cresp.clicked() {
                                        clicked_cell = Some(cell.clone());
                                    }
                                } else if v_covered.contains(&(r, c)) {
                                    let (_, cresp) = ui
                                        .row()
                                        .w(CELL_W as u32)
                                        .h(24)
                                        .px(4)
                                        .items_center()
                                        .bg(if is_row_hov {
                                            Color::hex(0x163147)
                                        } else {
                                            Color::hex(0x141822)
                                        })
                                        .border(
                                            1,
                                            if is_row_hov {
                                                Color::hex(0x38BDF8)
                                            } else {
                                                Color::hex(0x232A38)
                                            },
                                        )
                                        .children_with_response(|ui| {
                                            ui.text("↳").text_size(10).muted();
                                        });
                                    if cresp.hovered() {
                                        hovered_row = Some(r);
                                    }
                                } else {
                                    let (_, cresp) = ui
                                        .row()
                                        .w(CELL_W as u32)
                                        .h(24)
                                        .bg(if is_row_hov {
                                            Color::hex(0x163147)
                                        } else {
                                            Color::hex(0x12151B)
                                        })
                                        .border(
                                            1,
                                            if is_row_hov {
                                                Color::hex(0x38BDF8)
                                            } else {
                                                Color::hex(0x202530)
                                            },
                                        )
                                        .children_with_response(|_| {});
                                    if cresp.hovered() {
                                        hovered_row = Some(r);
                                    }
                                }
                            }
                        });
                    }
                });
            });

        if rows > max_rows || cols > max_cols {
            ui.text(format_args!(
                "Показана часть таблицы {max_rows}×{max_cols} из {rows}×{cols}"
            ))
            .text_size(10)
            .muted();
        }
    });

    state.orig_preview.right_hovered_cell = next_right_hov;
    if let Some(cell) = clicked_cell {
        state.orig_preview.selected_cell = Some((cell.row, cell.col));
        state.viewport.selected_row = Some((block_id.to_string(), cell.row));
        if let Some(wb) = state.orig_preview.workbook.as_ref()
            && let Some(sh) = wb.sheets.get(state.orig_preview.active_sheet)
        {
            let start_row = sh.start_row as usize;
            if cell.row >= start_row {
                state.orig_preview.row_page = (cell.row - start_row) / 100;
            }
        }
        state.select_cell(block_id, &cell);
        state.jump_to_block_row_print_page(block_id, Some(cell.row), worker);
        state.inspector_mode = InspectorMode::Edit;
    }
    hovered_row
}
