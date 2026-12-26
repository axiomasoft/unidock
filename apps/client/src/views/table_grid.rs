//! Scrollable table grid renderer honoring `rowspan`/`colspan`, wrapping, and exact value states.

use std::collections::BTreeSet;

use cpui::{Color, Ui};

use crate::api::TableCell;
use crate::state::{AppState, InspectorMode};
use crate::views::{pill, value_state_colors, value_state_label_ru};

pub fn draw_table_grid(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    block_id: &str,
    rows: usize,
    cols: usize,
    cells: &[TableCell],
) {
    let mut covered: BTreeSet<(usize, usize)> = BTreeSet::new();
    let max_rows = rows.min(80);
    let max_cols = cols.min(24);
    let mut clicked_cell: Option<TableCell> = None;

    ui.column().w_fill().gap(4).children(|ui| {
        ui.text(format_args!(
            "Таблица {rows}×{cols} (ячеек: {}) — прокрутка по обеим осям",
            cells.len()
        ))
        .text_size(11)
        .muted();

        ui.scroll()
            .both_axes()
            .w_fill()
            .h(if max_rows <= 6 { 180 } else { 320 })
            .bg(Color::hex(0x10131A))
            .border(1, Color::hex(0x2A3140))
            .rounded(4)
            .p(4)
            .children(|ui| {
                ui.column().gap(2).children(|ui| {
                    for r in 0..max_rows {
                        ui.row().gap(2).children(|ui| {
                            for c in 0..max_cols {
                                if covered.contains(&(r, c)) {
                                    continue;
                                }
                                let cell_opt =
                                    cells.iter().find(|cell| cell.row == r && cell.col == c);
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
                                    let is_active = state.cell_edit.as_ref().is_some_and(|e| {
                                        e.block_id == block_id && e.row == r && e.col == c
                                    });
                                    let bg = if is_active {
                                        Color::hex(0x1E3A5F)
                                    } else if cell.critical {
                                        Color::hex(0x2B2113)
                                    } else if r == 0 {
                                        Color::hex(0x222938)
                                    } else {
                                        Color::hex(0x181D26)
                                    };
                                    let col_w = (128 * cs).min(420);
                                    let (_, cresp) = ui
                                        .column()
                                        .w(col_w)
                                        .p(4)
                                        .gap(2)
                                        .rounded(3)
                                        .bg(bg)
                                        .border(
                                            1,
                                            if is_active {
                                                Color::hex(0x3B82F6)
                                            } else {
                                                Color::hex(0x2E3647)
                                            },
                                        )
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
                                    if cresp.clicked() {
                                        clicked_cell = Some(cell.clone());
                                    }
                                } else {
                                    ui.row()
                                        .w(128)
                                        .h(24)
                                        .bg(Color::hex(0x12151B))
                                        .border(1, Color::hex(0x202530))
                                        .children(|_| {});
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

    if let Some(cell) = clicked_cell {
        state.select_cell(block_id, &cell);
        state.inspector_mode = InspectorMode::Edit;
    }
}
