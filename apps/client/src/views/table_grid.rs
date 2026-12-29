//! Continuous-scroll table grid with exact colspan widths, resizable height, and copy menu.

use std::collections::{BTreeSet, HashMap};

use cpui::{Color, CursorIcon, IconName, Ui};

use crate::api::{SnapshotTable, TableCell};
use crate::spreadsheet::col_index_to_excel_letters;
use crate::state::{AppState, BackgroundWorker, InspectorMode};
use crate::views::table_grid_helpers::{
    CELL_GAP, CELL_W, TABLE_COLS_PER_PAGE, TABLE_DEFAULT_LARGE_H, TABLE_DEFAULT_SMALL_H,
    WINDOW_EST_ROW_H, clamp_table_height, compute_cell_width_px, compute_visible_row_window,
    format_table_row_tsv,
};
use crate::views::{pill, value_state_colors, value_state_label_ru};

pub fn draw_table_grid(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    worker: &BackgroundWorker,
    block_id: &str,
    table: &SnapshotTable,
    row_filter: Option<&BTreeSet<usize>>,
) -> Option<usize> {
    let (rows, cols, cells) = (table.rows, table.cols, table.cells.as_slice());
    let all_visible_rows: Vec<usize> = match row_filter {
        Some(allowed) if !allowed.is_empty() => (0..rows).filter(|r| allowed.contains(r)).collect(),
        _ => (0..rows).collect(),
    };
    let total_vis_rows = all_visible_rows.len();
    let total_col_pages = cols.div_ceil(TABLE_COLS_PER_PAGE).max(1);
    let mut col_page = state
        .orig_preview
        .table_col_pages
        .get(block_id)
        .copied()
        .unwrap_or(0)
        .min(total_col_pages - 1);
    let col_start = col_page * TABLE_COLS_PER_PAGE;
    let col_end = (col_start + TABLE_COLS_PER_PAGE).min(cols);

    let default_h = if total_vis_rows <= 6 {
        TABLE_DEFAULT_SMALL_H
    } else {
        TABLE_DEFAULT_LARGE_H
    };
    let grid_h = state
        .orig_preview
        .table_heights
        .get(block_id)
        .copied()
        .map(clamp_table_height)
        .unwrap_or(default_h);
    let prev_scroll_y = state
        .orig_preview
        .table_scroll_y
        .get(block_id)
        .copied()
        .unwrap_or(0.0);
    let (win_start, win_end, top_spacer, bottom_spacer) =
        compute_visible_row_window(total_vis_rows, prev_scroll_y, grid_h);
    let window_rows = &all_visible_rows[win_start..win_end];
    let window_row_set: BTreeSet<usize> = window_rows.iter().copied().collect();

    let mut cell_map: HashMap<(usize, usize), &TableCell> = HashMap::with_capacity(cells.len());
    let mut h_covered: BTreeSet<(usize, usize)> = BTreeSet::new();
    let mut v_covered: BTreeSet<(usize, usize)> = BTreeSet::new();
    for cell in cells {
        cell_map.insert((cell.row, cell.col), cell);
        let rs = cell.rowspan.max(1);
        let cs = cell.colspan.max(1);
        if cell.row >= rows || cell.col >= col_end || cell.col + cs <= col_start {
            continue;
        }
        let r_end = (cell.row + rs).min(rows);
        let c_hi = (cell.col + cs).min(col_end);
        for rr in cell.row..r_end {
            if !window_row_set.contains(&rr) {
                continue;
            }
            for cc in cell.col.max(col_start)..c_hi {
                if rr == cell.row && cc > cell.col {
                    h_covered.insert((rr, cc));
                } else if rr > cell.row {
                    v_covered.insert((rr, cc));
                }
            }
        }
    }

    let mut clicked_cell: Option<TableCell> = None;
    let mut next_right_hov: Option<(usize, usize)> = None;
    let mut hovered_row: Option<usize> = None;
    let mut copy_notice: Option<String> = None;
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

    let header_txt = match (
        row_filter,
        all_visible_rows.first(),
        all_visible_rows.last(),
    ) {
        (Some(allowed), Some(first), Some(last)) if !allowed.is_empty() => format!(
            "Стр. печати {}: строки {}–{} из {} (таблица {rows}×{cols}, ячеек: {})",
            state.orig_preview.print_page_no,
            first + 1,
            last + 1,
            rows,
            cells.len()
        ),
        _ => format!(
            "Таблица {rows}×{cols} (ячеек: {}) — все строки, ПКМ: копировать",
            cells.len()
        ),
    };

    let mut scroll_resp_opt: Option<cpui::Response> = None;
    let mut handle_resp_opt: Option<cpui::Response> = None;
    let is_resizing_this = state
        .orig_preview
        .resizing_table
        .as_ref()
        .is_some_and(|(id, _, _)| id == block_id);

    ui.column().w_fill().gap(4).children(|ui| {
        ui.flow().w_fill().gap(8).items_center().children(|ui| {
            ui.text(header_txt).text_size(11).muted();
            ui.spacer();
            if total_col_pages > 1 {
                let c_lo = col_index_to_excel_letters(col_start);
                let c_hi = col_index_to_excel_letters(col_end.saturating_sub(1));
                if ui.button("←").small().disabled(col_page == 0).clicked() {
                    col_page -= 1;
                }
                ui.text(format_args!("Столбцы {c_lo}–{c_hi} из {cols}"))
                    .text_size(11)
                    .muted();
                if ui
                    .button("→")
                    .small()
                    .disabled(col_page + 1 >= total_col_pages)
                    .clicked()
                {
                    col_page += 1;
                }
            }
        });

        let (_, sresp) = ui
            .scroll()
            .both_axes()
            .w_fill()
            .h(grid_h.round() as u32)
            .bg(Color::hex(0x10131A))
            .border(1, Color::hex(0x2A3140))
            .rounded(4)
            .p(4)
            .children_with_response(|ui| {
                ui.column().gap(CELL_GAP as u32).children(|ui| {
                    if top_spacer > 0.0 {
                        ui.row().h(top_spacer.round() as u32).children(|_| {});
                    }
                    for &r in window_rows {
                        let is_row_hov = row_hov_left == Some(r);
                        let is_row_sel = row_sel == Some(r);
                        ui.row().gap(CELL_GAP as u32).children(|ui| {
                            for c in col_start..col_end {
                                if h_covered.contains(&(r, c)) {
                                    continue;
                                }
                                let (cresp, cell_text_opt, clicked_opt) =
                                    if let Some(cell) = cell_map.get(&(r, c)).copied() {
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
                                        let col_w = compute_cell_width_px(c, cs, col_end);
                                        let (_, resp) = ui
                                            .column()
                                            .w(col_w)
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
                                        if resp.hovered() {
                                            next_right_hov = Some((r, c));
                                            hovered_row = Some(r);
                                        }
                                        let clk = if resp.clicked() {
                                            Some(cell.clone())
                                        } else {
                                            None
                                        };
                                        (resp, Some(cell.text.as_str()), clk)
                                    } else if v_covered.contains(&(r, c)) {
                                        let (_, resp) = ui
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
                                        if resp.hovered() {
                                            hovered_row = Some(r);
                                        }
                                        (resp, None, None)
                                    } else {
                                        let (_, resp) = ui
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
                                        if resp.hovered() {
                                            hovered_row = Some(r);
                                        }
                                        (resp, None, None)
                                    };
                                if let Some(cell) = clicked_opt {
                                    clicked_cell = Some(cell);
                                }
                                let cell_text = cell_text_opt.unwrap_or("");
                                ui.context_menu(&cresp).children(|ui| {
                                    if ui
                                        .menu_item("Скопировать текст")
                                        .icon(IconName::Copy)
                                        .disabled(cell_text.is_empty())
                                        .clicked()
                                    {
                                        ui.copy_text(cell_text);
                                        copy_notice = Some("Текст ячейки скопирован".into());
                                    }
                                    if ui
                                        .menu_item("Скопировать строку")
                                        .icon(IconName::Copy)
                                        .clicked()
                                    {
                                        let tsv = format_table_row_tsv(table, r);
                                        ui.copy_text(&tsv);
                                        copy_notice = Some(format!("Строка {} скопирована", r + 1));
                                    }
                                });
                            }
                        });
                    }
                    if bottom_spacer > 0.0 {
                        ui.row().h(bottom_spacer.round() as u32).children(|_| {});
                    }
                });
            });
        scroll_resp_opt = Some(sresp);

        let grip_color = if is_resizing_this {
            Color::hex(0x38BDF8)
        } else {
            Color::hex(0x3A4559)
        };
        let (_, hresp) = ui
            .row()
            .w_fill()
            .h(10)
            .center()
            .rounded(2)
            .children_with_response(|ui| {
                ui.row()
                    .w(48)
                    .h(3)
                    .rounded(2)
                    .bg(grip_color)
                    .children(|_| {});
            });
        ui.tooltip_with(&hresp, "Потяните вверх/вниз, чтобы изменить высоту таблицы");
        if hresp.hovered() || is_resizing_this {
            ui.set_cursor(CursorIcon::ResizeVertical);
        }
        handle_resp_opt = Some(hresp);
    });

    if let Some(sresp) = scroll_resp_opt {
        if let Some(m) = ui.scroll_metrics(&sresp) {
            state
                .orig_preview
                .table_scroll_y
                .insert(block_id.to_string(), m.offset);
        }
        if let Some((target_bid, target_row)) = state.orig_preview.pending_table_scroll_row.as_ref()
            && target_bid == block_id
        {
            if let Some(pos) = all_visible_rows.iter().position(|&r| r == *target_row) {
                let target_y = pos as f32 * WINDOW_EST_ROW_H;
                ui.set_scroll_offset(&sresp, target_y);
                state
                    .orig_preview
                    .table_scroll_y
                    .insert(block_id.to_string(), target_y);
            }
            state.orig_preview.pending_table_scroll_row = None;
        }
    }

    if let Some(hresp) = handle_resp_opt {
        let input = ui.input();
        if hresp.hovered()
            && input.pressed
            && let Some((_, py)) = input.pointer
        {
            state.orig_preview.resizing_table = Some((block_id.to_string(), py, grid_h));
        }
        if let Some((id, start_y, start_h)) = state.orig_preview.resizing_table.clone()
            && id == block_id
        {
            if input.down
                && let Some((_, py)) = input.pointer
            {
                let next_h = clamp_table_height(start_h + (py - start_y));
                state
                    .orig_preview
                    .table_heights
                    .insert(block_id.to_string(), next_h);
            } else {
                state.orig_preview.resizing_table = None;
            }
        }
    }

    state
        .orig_preview
        .table_col_pages
        .insert(block_id.to_string(), col_page);
    state.orig_preview.right_hovered_cell = next_right_hov;
    if let Some(msg) = copy_notice {
        state.set_info(msg);
    }
    if let Some(cell) = clicked_cell {
        state.orig_preview.selected_cell = Some((cell.row, cell.col));
        state.viewport.selected_row = Some((block_id.to_string(), cell.row));
        if let Some(wb) = state.orig_preview.workbook.as_ref()
            && let Some(sh) = wb.sheets.get(state.orig_preview.active_sheet)
        {
            let start_row = sh.start_row as usize;
            let start_col = sh.start_col as usize;
            if cell.row >= start_row {
                state.orig_preview.pending_sheet_scroll_row = Some(cell.row - start_row);
            }
            if cell.col >= start_col {
                state.orig_preview.sheet_col_page = (cell.col - start_col) / TABLE_COLS_PER_PAGE;
            }
        }
        state.select_cell(block_id, &cell);
        state.jump_to_block_row_print_page(block_id, Some(cell.row), worker);
        state.inspector_mode = InspectorMode::Edit;
    }
    hovered_row
}
