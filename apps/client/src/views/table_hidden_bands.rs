//! Clickable hidden-row band expand/collapse helpers and inline hidden row rendering.

use std::collections::{BTreeSet, HashMap};

use cpui::{CursorIcon, IconName, Ui};

use crate::api::{HiddenBand, HiddenRowCell, HiddenRowEntry, HiddenRowsResponse, SnapshotTable};
use crate::spreadsheet::{CellKind, col_index_to_excel_letters};
use crate::state::{AppState, BackgroundWorker, WorkerCmd};
use crate::views::palette::studio_palette;
use crate::views::table_grid_helpers::{
    CELL_GAP, CELL_W, DisplayRow, draw_row_number_gutter, format_hidden_band_label_ru,
};

pub const HIDDEN_ROWS_PAGE_LIMIT: usize = 1000;

/// Stable key identifying a hidden band within a table block.
pub fn hidden_band_key(block_id: &str, band: &HiddenBand) -> String {
    format!("{block_id}:{}-{}", band.row_start, band.row_end)
}

/// Extract worksheet part id (`sheet1`) from a block id (`sheet1:table`).
pub fn part_from_block_id(block_id: &str) -> String {
    block_id.split(':').next().unwrap_or(block_id).to_string()
}

/// Expand any open cached hidden bands inline into virtualized `DisplayRow` entries.
pub fn build_display_rows_with_expanded(
    base_rows: Vec<DisplayRow>,
    block_id: &str,
    table: &SnapshotTable,
    open_bands: &BTreeSet<String>,
    cache: &HashMap<String, HiddenRowsResponse>,
) -> Vec<DisplayRow> {
    if open_bands.is_empty() || cache.is_empty() {
        return base_rows;
    }
    let mut out = Vec::with_capacity(base_rows.len());
    for item in base_rows {
        out.push(item);
        if let DisplayRow::Band(bi) = item
            && let Some(band) = table.hidden_bands.get(bi)
        {
            let key = hidden_band_key(block_id, band);
            if open_bands.contains(&key)
                && let Some(resp) = cache.get(&key)
            {
                for ei in 0..resp.rows.len() {
                    out.push(DisplayRow::HiddenExpanded {
                        band_idx: bi,
                        entry_idx: ei,
                    });
                }
                if resp.truncated {
                    out.push(DisplayRow::HiddenLoadMore(bi));
                }
            }
        }
    }
    out
}

/// Render a clickable purple divider bar that toggles expansion of a hidden band.
pub fn draw_clickable_hidden_band_bar(
    ui: &mut Ui<'_>,
    band: &HiddenBand,
    is_open: bool,
    is_loading: bool,
    loaded_count: Option<usize>,
) -> bool {
    let p = studio_palette(ui.theme());
    let r1 = band.row_start + 1;
    let r2 = band.row_end + 1;
    let label = if is_loading {
        format!("Загрузка скрытых строк ({r1}–{r2})…")
    } else if is_open {
        let shown = loaded_count.unwrap_or(0);
        format!(
            "▾ Скрыто {} строк ({r1}–{r2}) (показано {shown}) · нажмите, чтобы свернуть",
            band.row_count
        )
    } else {
        format!(
            "{} · нажмите, чтобы раскрыть",
            format_hidden_band_label_ru(band)
        )
    };
    let (_, resp) = ui
        .row()
        .w_fill()
        .px(8)
        .py(5)
        .rounded(3)
        .bg(if is_open { p.band_open_bg } else { p.band_bg })
        .border(
            1,
            if is_open {
                p.band_open_border
            } else {
                p.band_border
            },
        )
        .children_with_response(|ui| {
            ui.text(label)
                .text_size(10)
                .font_semibold()
                .text_color(p.band_fg);
        });
    if resp.hovered() {
        ui.set_cursor(CursorIcon::Pointer);
    }
    resp.clicked()
}

/// Render a clickable footer bar to fetch the next chunk of hidden rows.
pub fn draw_load_more_band_bar(ui: &mut Ui<'_>, shown: usize, total: usize) -> bool {
    let p = studio_palette(ui.theme());
    let (_, resp) = ui
        .row()
        .w_fill()
        .px(8)
        .py(4)
        .rounded(3)
        .bg(p.band_more_bg)
        .border(1, p.band_more_border)
        .children_with_response(|ui| {
            ui.text(format_args!(
                "Показать ещё скрытые строки (показано {shown} из {total})…"
            ))
            .text_size(10)
            .text_color(p.band_more_fg);
        });
    if resp.hovered() {
        ui.set_cursor(CursorIcon::Pointer);
    }
    resp.clicked()
}

/// Render one expanded hidden row aligned with the visible columns and Excel row gutter.
pub fn draw_expanded_hidden_row(
    ui: &mut Ui<'_>,
    entry: &HiddenRowEntry,
    page_cols: &[usize],
) -> Option<String> {
    let p = studio_palette(ui.theme());
    let mut copy_notice: Option<String> = None;
    let by_col: HashMap<usize, &HiddenRowCell> = entry.cells.iter().map(|c| (c.col, c)).collect();
    ui.row().gap(CELL_GAP as u32).children(|ui| {
        draw_row_number_gutter(ui, entry.row);
        for &vc in page_cols {
            let cell_opt = by_col.get(&vc).copied();
            let txt = cell_opt.map(|c| c.text.as_str()).unwrap_or("");
            let is_err = cell_opt.is_some_and(|c| c.cell_type == "e" || c.text.starts_with('#'));
            let is_zero = txt == "0" || txt == "0.0";
            let fg = if is_err {
                p.err_fg
            } else if is_zero {
                p.muted_fg
            } else {
                p.text_fg
            };
            let (_, cresp) = ui
                .row()
                .w(CELL_W as u32)
                .px(4)
                .py(3)
                .rounded(2)
                .bg(p.hidden_row_bg)
                .border(1, p.hidden_row_border)
                .children_with_response(|ui| {
                    if txt.is_empty() {
                        ui.text(" ").text_size(10);
                    } else {
                        ui.text(txt).text_size(10).text_color(fg);
                    }
                });
            ui.context_menu(&cresp).children(|ui| {
                if ui
                    .menu_item("Скопировать текст")
                    .icon(IconName::Copy)
                    .disabled(txt.is_empty())
                    .clicked()
                {
                    ui.copy_text(txt);
                    copy_notice = Some("Текст ячейки скопирован".into());
                }
                if ui
                    .menu_item("Скопировать строку")
                    .icon(IconName::Copy)
                    .clicked()
                {
                    let line = page_cols
                        .iter()
                        .map(|c| by_col.get(c).map(|x| x.text.as_str()).unwrap_or(""))
                        .collect::<Vec<_>>()
                        .join("\t");
                    ui.copy_text(&line);
                    copy_notice = Some(format!("Скрытая строка {} скопирована", entry.row + 1));
                }
            });
        }
    });
    copy_notice
}

/// Build hidden rows directly from an already loaded `calamine` workbook (fallback for non-XLSX).
fn build_hidden_rows_from_workbook(
    state: &AppState,
    part: &str,
    band: &HiddenBand,
) -> Option<HiddenRowsResponse> {
    let wb = state.orig_preview.workbook.as_ref()?;
    let sh = wb.sheets.get(state.orig_preview.active_sheet)?;
    let start_r = sh.start_row as usize;
    let start_c = sh.start_col as usize;
    let mut rows = Vec::new();
    for abs_r in band.row_start..=band.row_end {
        let Some(local_r) = abs_r.checked_sub(start_r) else {
            continue;
        };
        let Some(row_cells) = sh.rows.get(local_r) else {
            continue;
        };
        let cells: Vec<HiddenRowCell> = row_cells
            .iter()
            .enumerate()
            .filter(|(_, sc)| sc.kind != CellKind::Empty)
            .map(|(ci, sc)| {
                let abs_c = start_c + ci;
                HiddenRowCell {
                    cell_ref: format!("{}{}", col_index_to_excel_letters(abs_c), abs_r + 1),
                    col: abs_c,
                    text: sc.text.clone(),
                    cell_type: match sc.kind {
                        CellKind::Error => "e",
                        CellKind::Number => "n",
                        _ => "s",
                    }
                    .to_string(),
                }
            })
            .collect();
        if !cells.is_empty() {
            rows.push(HiddenRowEntry {
                row: abs_r,
                hidden: true,
                cells,
            });
        }
    }
    let total_rows = rows.len();
    Some(HiddenRowsResponse {
        schema: "review-hidden-rows/1".into(),
        doc_id: state.selected_doc_id.clone().unwrap_or_default(),
        part: part.to_string(),
        row_start: band.row_start,
        row_end: band.row_end,
        total_rows,
        offset: 0,
        truncated: false,
        rows,
    })
}

pub enum NonDataRowAction {
    None,
    ToggleBand(usize),
    LoadMoreBand(usize),
    CopyNotice(String),
}

/// Render a band toggle bar, expanded hidden row, or load-more bar for non-data `DisplayRow` items.
pub fn draw_non_data_row(
    ui: &mut Ui<'_>,
    state: &AppState,
    block_id: &str,
    table: &SnapshotTable,
    item: DisplayRow,
    page_cols: &[usize],
) -> NonDataRowAction {
    match item {
        DisplayRow::Band(bi) => {
            let band = &table.hidden_bands[bi];
            let key = hidden_band_key(block_id, band);
            let is_open = state.orig_preview.open_hidden_bands.contains(&key);
            let is_loading = state.orig_preview.loading_hidden_bands.contains(&key);
            let loaded = state
                .orig_preview
                .expanded_hidden_bands
                .get(&key)
                .map(|r| r.rows.len());
            if draw_clickable_hidden_band_bar(ui, band, is_open, is_loading, loaded) {
                return NonDataRowAction::ToggleBand(bi);
            }
        }
        DisplayRow::HiddenExpanded {
            band_idx,
            entry_idx,
        } => {
            let key = hidden_band_key(block_id, &table.hidden_bands[band_idx]);
            if let Some(entry) = state
                .orig_preview
                .expanded_hidden_bands
                .get(&key)
                .and_then(|r| r.rows.get(entry_idx))
                && let Some(msg) = draw_expanded_hidden_row(ui, entry, page_cols)
            {
                return NonDataRowAction::CopyNotice(msg);
            }
        }
        DisplayRow::HiddenLoadMore(bi) => {
            let key = hidden_band_key(block_id, &table.hidden_bands[bi]);
            if let Some(r) = state.orig_preview.expanded_hidden_bands.get(&key)
                && draw_load_more_band_bar(ui, r.rows.len(), r.total_rows)
            {
                return NonDataRowAction::LoadMoreBand(bi);
            }
        }
        DisplayRow::Data(_) => {}
    }
    NonDataRowAction::None
}

/// Toggle or load-more handler invoked after `table_grid` finishes building the frame.
pub fn handle_band_action(
    state: &mut AppState,
    worker: &BackgroundWorker,
    block_id: &str,
    table: &SnapshotTable,
    toggle_idx: Option<usize>,
    load_more_idx: Option<usize>,
) {
    let Some(doc) = state.active_doc.clone() else {
        return;
    };
    let part = part_from_block_id(block_id);
    if let Some(bi) = toggle_idx
        && let Some(band) = table.hidden_bands.get(bi)
    {
        let key = hidden_band_key(block_id, band);
        if state.orig_preview.open_hidden_bands.remove(&key) {
            return;
        }
        if state.orig_preview.expanded_hidden_bands.contains_key(&key) {
            state.orig_preview.open_hidden_bands.insert(key);
            return;
        }
        let is_xlsx = matches!(doc.format.to_ascii_lowercase().as_str(), "xlsx" | "xlsm");
        if !is_xlsx && let Some(resp) = build_hidden_rows_from_workbook(state, &part, band) {
            state
                .orig_preview
                .expanded_hidden_bands
                .insert(key.clone(), resp);
            state.orig_preview.open_hidden_bands.insert(key);
            return;
        }
        if state.orig_preview.loading_hidden_bands.insert(key.clone()) {
            state.orig_preview.open_hidden_bands.insert(key.clone());
            worker.send(WorkerCmd::LoadHiddenRows {
                doc_id: doc.doc_id,
                band_key: key,
                part,
                row_start: band.row_start,
                row_end: band.row_end,
                offset: 0,
                limit: HIDDEN_ROWS_PAGE_LIMIT,
            });
        }
    } else if let Some(bi) = load_more_idx
        && let Some(band) = table.hidden_bands.get(bi)
    {
        let key = hidden_band_key(block_id, band);
        let offset = state
            .orig_preview
            .expanded_hidden_bands
            .get(&key)
            .map(|r| r.rows.len())
            .unwrap_or(0);
        if state.orig_preview.loading_hidden_bands.insert(key.clone()) {
            worker.send(WorkerCmd::LoadHiddenRows {
                doc_id: doc.doc_id,
                band_key: key,
                part,
                row_start: band.row_start,
                row_end: band.row_end,
                offset,
                limit: HIDDEN_ROWS_PAGE_LIMIT,
            });
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn builds_band_keys_and_expands_cached_hidden_rows() {
        let band = HiddenBand {
            row_start: 12,
            row_end: 24,
            row_count: 13,
            cell_count: 20,
            nonzero_count: 0,
            error_count: 0,
            kind: "hidden_noise".into(),
        };
        let key = hidden_band_key("sheet1:table", &band);
        assert_eq!(key, "sheet1:table:12-24");
        assert_eq!(part_from_block_id("sheet1:table"), "sheet1");
        let table = SnapshotTable {
            rows: 30,
            cols: 2,
            cells: vec![],
            hidden_bands: vec![band],
            hidden_cols: vec![],
            hidden_col_cell_count: 0,
            print_area: None,
            source_rows: None,
            source_cols: None,
        };
        let mut open = BTreeSet::new();
        open.insert(key.clone());
        let mut cache = HashMap::new();
        cache.insert(
            key,
            HiddenRowsResponse {
                schema: "review-hidden-rows/1".into(),
                doc_id: "D1".into(),
                part: "sheet1".into(),
                row_start: 12,
                row_end: 24,
                total_rows: 3,
                offset: 0,
                truncated: true,
                rows: vec![
                    HiddenRowEntry {
                        row: 12,
                        hidden: true,
                        cells: vec![],
                    },
                    HiddenRowEntry {
                        row: 13,
                        hidden: true,
                        cells: vec![],
                    },
                ],
            },
        );
        let expanded = build_display_rows_with_expanded(
            vec![
                DisplayRow::Data(11),
                DisplayRow::Band(0),
                DisplayRow::Data(25),
            ],
            "sheet1:table",
            &table,
            &open,
            &cache,
        );
        assert_eq!(
            expanded,
            vec![
                DisplayRow::Data(11),
                DisplayRow::Band(0),
                DisplayRow::HiddenExpanded {
                    band_idx: 0,
                    entry_idx: 0,
                },
                DisplayRow::HiddenExpanded {
                    band_idx: 0,
                    entry_idx: 1,
                },
                DisplayRow::HiddenLoadMore(0),
                DisplayRow::Data(25),
            ]
        );
    }
}
