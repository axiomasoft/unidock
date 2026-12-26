//! Structured table grid renderer honoring `rowspan`/`colspan` and exact value states.

use std::collections::BTreeSet;

use cpui::{Color, Ui};

use crate::api::TableCell;
use crate::state::AppState;
use crate::views::{pill, value_state_colors};

pub fn draw_table_grid(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    block_id: &str,
    rows: usize,
    cols: usize,
    cells: &[TableCell],
) {
    let mut covered: BTreeSet<(usize, usize)> = BTreeSet::new();
    let max_rows = rows.min(64);
    let max_cols = cols.min(20);
    let mut clicked_cell: Option<TableCell> = None;

    ui.column().w_fill().gap(2).children(|ui| {
        ui.text(format_args!("Table {rows}x{cols} ({} cells)", cells.len()))
            .text_size(10)
            .muted();
        for r in 0..max_rows {
            ui.row().w_fill().gap(2).children(|ui| {
                for c in 0..max_cols {
                    if covered.contains(&(r, c)) {
                        continue;
                    }
                    let cell_opt = cells.iter().find(|cell| cell.row == r && cell.col == c);
                    if let Some(cell) = cell_opt {
                        let rs = cell.rowspan.max(1);
                        let cs = cell.colspan.max(1);
                        for rr in r..(r + rs) {
                            for cc in c..(c + cs) {
                                if (rr, cc) != (r, c) {
                                    covered.insert((rr, cc));
                                }
                            }
                        }
                        let is_active = state
                            .cell_edit
                            .as_ref()
                            .is_some_and(|e| e.block_id == block_id && e.row == r && e.col == c);
                        let bg = if is_active {
                            Color::hex(0x1E3A5F)
                        } else if cell.critical {
                            Color::hex(0x2D2315)
                        } else {
                            Color::hex(0x1D222C)
                        };
                        let (_, cresp) = ui
                            .column()
                            .p(3)
                            .gap(1)
                            .rounded(3)
                            .bg(bg)
                            .border(1, Color::hex(0x333B4D))
                            .children_with_response(|ui| {
                                if rs > 1 || cs > 1 {
                                    ui.text(format_args!("[{rs}x{cs}]"))
                                        .text_size(9)
                                        .text_color(Color::hex(0x7DD3FC));
                                }
                                let display = if cell.text.is_empty() {
                                    "\"\""
                                } else {
                                    cell.text.as_str()
                                };
                                ui.text(display).text_size(11);
                                if let Some(vs) = cell.value_state.as_deref() {
                                    let (vbg, vfg) = value_state_colors(vs);
                                    pill(ui, vs, vbg, vfg);
                                }
                            });
                        if cresp.clicked() {
                            clicked_cell = Some(cell.clone());
                        }
                    } else {
                        ui.row()
                            .w(28)
                            .h(20)
                            .bg(Color::hex(0x12151B))
                            .border(1, Color::hex(0x222733))
                            .children(|_| {});
                    }
                }
            });
        }
        if rows > max_rows || cols > max_cols {
            ui.text(format_args!(
                "(showing {max_rows}x{max_cols} preview of {rows}x{cols})"
            ))
            .text_size(10)
            .muted();
        }
    });

    if let Some(cell) = clicked_cell {
        state.select_cell(block_id, &cell);
    }
}
