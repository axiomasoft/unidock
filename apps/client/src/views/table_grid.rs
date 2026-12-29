//! Continuous-scroll table grid with exact colspan widths, resizable height, and copy menu.

use std::collections::{BTreeSet, HashMap};

use cpui::{CursorIcon, IconName, Ui};

use crate::api::{SnapshotTable, TableCell};
use crate::spreadsheet::col_index_to_excel_letters;
use crate::state::{AppState, BackgroundWorker, InspectorMode};
use crate::views::palette::studio_palette;
use crate::views::table_grid_helpers::{
    CELL_GAP, CELL_W, DisplayRow, TABLE_COLS_PER_PAGE, TABLE_DEFAULT_LARGE_H,
    TABLE_DEFAULT_SMALL_H, WINDOW_EST_ROW_H, build_sparse_display_rows, build_visible_cols,
    clamp_table_height, compute_sparse_cell_width_px, compute_visible_row_window,
    draw_row_number_gutter, draw_table_col_header, format_table_row_tsv,
};
use crate::views::table_hidden_bands::{
    NonDataRowAction, build_display_rows_with_expanded, draw_non_data_row, handle_band_action,
};
use crate::views::{pill, value_state_colors_themed, value_state_label_ru};

pub fn draw_table_grid(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    worker: &BackgroundWorker,
    block_id: &str,
    table: &SnapshotTable,
    row_filter: Option<&BTreeSet<usize>>,
) -> Option<usize> {
    let t = ui.theme();
    let p = studio_palette(t);
    let (rows, cols, cells) = (table.rows, table.cols, table.cells.as_slice());
    let base_rows = build_sparse_display_rows(table, row_filter);
    let display_rows = build_display_rows_with_expanded(
        base_rows,
        block_id,
        table,
        &state.orig_preview.open_hidden_bands,
        &state.orig_preview.expanded_hidden_bands,
    );
    let mut band_toggle: Option<usize> = None;
    let mut band_load_more: Option<usize> = None;
    let vis_cols = build_visible_cols(table);
    let total_vis_rows = display_rows.len();
    let total_vis_cols = vis_cols.len().max(1);
    let total_col_pages = total_vis_cols.div_ceil(TABLE_COLS_PER_PAGE).max(1);
    let mut col_page = state
        .orig_preview
        .table_col_pages
        .get(block_id)
        .copied()
        .unwrap_or(0)
        .min(total_col_pages - 1);
    let col_pos_start = col_page * TABLE_COLS_PER_PAGE;
    let col_pos_end = (col_pos_start + TABLE_COLS_PER_PAGE).min(vis_cols.len());
    let page_cols = &vis_cols[col_pos_start..col_pos_end];
    let col_start = page_cols.first().copied().unwrap_or(0);
    let col_end = page_cols.last().map(|c| c + 1).unwrap_or(0);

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
    let window_items = &display_rows[win_start..win_end];
    let window_row_set: BTreeSet<usize> = window_items
        .iter()
        .filter_map(|it| match it {
            DisplayRow::Data(r) => Some(*r),
            DisplayRow::Band(_)
            | DisplayRow::HiddenExpanded { .. }
            | DisplayRow::HiddenLoadMore(_) => None,
        })
        .collect();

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

    let hidden_note = if table.hidden_cols.is_empty() {
        String::new()
    } else {
        format!(" · скрыто стлб.: {}", table.hidden_cols.len())
    };
    let header_txt = match (row_filter, window_row_set.first(), window_row_set.last()) {
        (Some(allowed), Some(first), Some(last)) if !allowed.is_empty() => format!(
            "Стр. печати {}: строки {}–{} из {} (таблица {rows}×{cols}, ячеек: {}{hidden_note})",
            state.orig_preview.print_page_no,
            first + 1,
            last + 1,
            rows,
            cells.len()
        ),
        _ => format!(
            "Таблица {rows}×{cols} (ячеек: {}{hidden_note}) — ПКМ: копировать",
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
            .bg(p.grid_bg)
            .border(1, p.grid_border)
            .rounded(4)
            .p(4)
            .children_with_response(|ui| {
                ui.column().gap(CELL_GAP as u32).children(|ui| {
                    draw_table_col_header(ui, page_cols);
                    if top_spacer > 0.0 {
                        ui.row().h(top_spacer.round() as u32).children(|_| {});
                    }
                    for &item in window_items {
                        let DisplayRow::Data(r) = item else {
                            match draw_non_data_row(ui, state, block_id, table, item, page_cols) {
                                NonDataRowAction::ToggleBand(bi) => band_toggle = Some(bi),
                                NonDataRowAction::LoadMoreBand(bi) => band_load_more = Some(bi),
                                NonDataRowAction::CopyNotice(msg) => copy_notice = Some(msg),
                                NonDataRowAction::None => {}
                            }
                            continue;
                        };
                        let is_row_hov = row_hov_left == Some(r);
                        let is_row_sel = row_sel == Some(r);
                        ui.row().gap(CELL_GAP as u32).children(|ui| {
                            draw_row_number_gutter(ui, r);
                            let mut pos = 0usize;
                            while pos < page_cols.len() {
                                let c = page_cols[pos];
                                if h_covered.contains(&(r, c)) {
                                    pos += 1;
                                    continue;
                                }
                                let mut advance = 1usize;
                                let (cresp, cell_text_opt, clicked_opt) = if let Some(cell) =
                                    cell_map.get(&(r, c)).copied()
                                {
                                    let rs = cell.rowspan.max(1);
                                    let cs = cell.colspan.max(1);
                                    let (col_w, eff_span) =
                                        compute_sparse_cell_width_px(pos, c, cs, page_cols);
                                    advance = eff_span;
                                    let is_active = state.cell_edit.as_ref().is_some_and(|e| {
                                        e.block_id == block_id && e.row == r && e.col == c
                                    }) || active_sel == Some((r, c));
                                    let is_hov = active_hov == Some((r, c));
                                    let bg = if is_active {
                                        p.cell_sel_bg
                                    } else if is_hov || is_row_hov {
                                        p.cell_hov_bg
                                    } else if is_row_sel {
                                        p.cell_row_sel_bg
                                    } else if cell.critical {
                                        p.cell_crit_bg
                                    } else if r == 0 {
                                        p.cell_hdr_bg
                                    } else {
                                        p.cell_bg
                                    };
                                    let border = if is_active || is_row_sel {
                                        p.card_selected_border
                                    } else if is_hov || is_row_hov {
                                        p.card_hover_border
                                    } else {
                                        p.cell_border
                                    };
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
                                                    .text_color(p.info_fg);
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
                                                let (vbg, vfg) = value_state_colors_themed(t, vs);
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
                                            p.cell_hov_bg
                                        } else {
                                            p.cell_vmerge_bg
                                        })
                                        .border(
                                            1,
                                            if is_row_hov {
                                                p.card_hover_border
                                            } else {
                                                p.cell_vmerge_border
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
                                            p.cell_hov_bg
                                        } else {
                                            p.cell_empty_bg
                                        })
                                        .border(
                                            1,
                                            if is_row_hov {
                                                p.card_hover_border
                                            } else {
                                                p.cell_empty_border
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
                                pos += advance;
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
            p.card_hover_border
        } else {
            p.panel_border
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
            if let Some(pos) = display_rows
                .iter()
                .position(|it| *it == DisplayRow::Data(*target_row))
            {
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
    handle_band_action(state, worker, block_id, table, band_toggle, band_load_more);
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
