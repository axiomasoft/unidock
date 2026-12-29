//! Pure layout, viewport windowing, sparse hidden-zone, and clipboard helpers for the table grid.

use std::collections::BTreeSet;

use cpui::Ui;

use crate::api::{HiddenBand, SnapshotTable};
use crate::spreadsheet::col_index_to_excel_letters;
use crate::views::palette::studio_palette;

pub const CELL_W: usize = 128;
pub const CELL_GAP: usize = 2;
pub const TABLE_COLS_PER_PAGE: usize = 24;
pub const ROW_GUTTER_W: u32 = 44;

pub const DIRECT_RENDER_ROW_LIMIT: usize = 600;
pub const WINDOW_EST_ROW_H: f32 = 34.0;
pub const WINDOW_OVERSCAN_ROWS: usize = 25;
pub const TABLE_MIN_H: f32 = 160.0;
pub const TABLE_MAX_H: f32 = 1200.0;
pub const TABLE_DEFAULT_SMALL_H: f32 = 200.0;
pub const TABLE_DEFAULT_LARGE_H: f32 = 460.0;

/// Clamp a user-resized table viewport height to sensible interactive bounds.
pub fn clamp_table_height(h: f32) -> f32 {
    h.clamp(TABLE_MIN_H, TABLE_MAX_H)
}

/// Compute which slice of rows to build for continuous scrolling.
///
/// Tables up to `DIRECT_RENDER_ROW_LIMIT` rows (including 505-row `EST-XLSX-LSR-001`)
/// render every row directly with exact variable heights and zero spacers.
/// Larger tables transparently window only visible rows plus overscan.
pub fn compute_visible_row_window(
    total_rows: usize,
    scroll_y: f32,
    viewport_h: f32,
) -> (usize, usize, f32, f32) {
    if total_rows <= DIRECT_RENDER_ROW_LIMIT {
        return (0, total_rows, 0.0, 0.0);
    }
    let anchor = (scroll_y.max(0.0) / WINDOW_EST_ROW_H).floor() as usize;
    let first = anchor.saturating_sub(WINDOW_OVERSCAN_ROWS).min(total_rows);
    let visible_count = (viewport_h.max(1.0) / WINDOW_EST_ROW_H).ceil() as usize;
    let end = (first + visible_count + WINDOW_OVERSCAN_ROWS * 2).min(total_rows);
    let top_spacer = first as f32 * WINDOW_EST_ROW_H;
    let bottom_spacer = total_rows.saturating_sub(end) as f32 * WINDOW_EST_ROW_H;
    (first, end, top_spacer, bottom_spacer)
}

/// Compute exact pixel width for a cell spanning `colspan` columns within `col..col_end`.
///
/// Unlike legacy 800 px clamping, this lets wide merged headers (e.g. 1×12) span the full
/// width of the underlying columns while still preventing malformed oversized spans
/// (e.g. `colspan=36` in a 2-column sheet) from overflowing past `col_end`.
pub fn compute_cell_width_px(col: usize, colspan: usize, col_end: usize) -> u32 {
    let max_span = col_end.saturating_sub(col).max(1);
    let eff_cs = colspan.max(1).min(max_span);
    (CELL_W * eff_cs + CELL_GAP * eff_cs.saturating_sub(1)) as u32
}

/// Format all cells belonging to `row` as a tab-separated line suitable for clipboard paste.
///
/// Interior empty columns are preserved; trailing empty columns are trimmed.
pub fn format_table_row_tsv(table: &SnapshotTable, row: usize) -> String {
    let mut max_col = table.cols;
    for cell in &table.cells {
        if cell.row == row && cell.col + 1 > max_col {
            max_col = cell.col + 1;
        }
    }
    if max_col == 0 {
        return String::new();
    }
    let mut cols: Vec<&str> = vec![""; max_col];
    for cell in &table.cells {
        if cell.row == row {
            cols[cell.col] = cell.text.as_str();
        }
    }
    while cols.last().is_some_and(|s| s.is_empty()) {
        cols.pop();
    }
    cols.join("\t")
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DisplayRow {
    Data(usize),
    Band(usize),
    HiddenExpanded { band_idx: usize, entry_idx: usize },
    HiddenLoadMore(usize),
}

/// Build visible column indices excluding `table.hidden_cols` (falls back to all if empty).
pub fn build_visible_cols(table: &SnapshotTable) -> Vec<usize> {
    let hidden: BTreeSet<usize> = table.hidden_cols.iter().copied().collect();
    let vis: Vec<usize> = (0..table.cols).filter(|c| !hidden.contains(c)).collect();
    if vis.is_empty() && table.cols > 0 {
        (0..table.cols).collect()
    } else {
        vis
    }
}

/// Build sparse display rows (data rows interleaved with `hidden_bands` dividers).
pub fn build_sparse_display_rows(
    table: &SnapshotTable,
    row_filter: Option<&BTreeSet<usize>>,
) -> Vec<DisplayRow> {
    let has_bands = !table.hidden_bands.is_empty();
    let data_rows: Vec<usize> = if has_bands || table.rows > 100 {
        let mut pop: BTreeSet<usize> = BTreeSet::new();
        for c in &table.cells {
            let rs = c.rowspan.max(1);
            for rr in c.row..c.row.saturating_add(rs) {
                if rr < table.rows && row_filter.is_none_or(|f| f.is_empty() || f.contains(&rr)) {
                    pop.insert(rr);
                }
            }
        }
        pop.into_iter().collect()
    } else {
        match row_filter {
            Some(f) if !f.is_empty() => (0..table.rows).filter(|r| f.contains(r)).collect(),
            _ => (0..table.rows).collect(),
        }
    };
    if !has_bands || row_filter.is_some_and(|f| !f.is_empty()) {
        return data_rows.into_iter().map(DisplayRow::Data).collect();
    }
    let mut band_order: Vec<usize> = (0..table.hidden_bands.len()).collect();
    band_order.sort_by_key(|&i| table.hidden_bands[i].row_start);
    let mut out = Vec::with_capacity(data_rows.len() + band_order.len());
    let mut bi = 0;
    for r in data_rows {
        while bi < band_order.len() && table.hidden_bands[band_order[bi]].row_start < r {
            out.push(DisplayRow::Band(band_order[bi]));
            bi += 1;
        }
        out.push(DisplayRow::Data(r));
    }
    while bi < band_order.len() {
        out.push(DisplayRow::Band(band_order[bi]));
        bi += 1;
    }
    out
}

/// Compute visible colspan count and pixel width for a cell spanning across possibly hidden columns.
pub fn compute_sparse_cell_width_px(
    col_pos: usize,
    orig_col: usize,
    colspan: usize,
    page_cols: &[usize],
) -> (u32, usize) {
    let limit = orig_col.saturating_add(colspan.max(1));
    let mut eff = 0usize;
    while col_pos + eff < page_cols.len() && page_cols[col_pos + eff] < limit {
        eff += 1;
    }
    let span = eff.max(1);
    let width = (CELL_W * span + CELL_GAP * span.saturating_sub(1)) as u32;
    (width, span)
}

/// Format a concise Russian divider label describing a collapsed hidden-row band.
pub fn format_hidden_band_label_ru(band: &HiddenBand) -> String {
    let r1 = band.row_start + 1;
    let r2 = band.row_end + 1;
    if band.error_count > 0 {
        format!(
            "▸ Скрыто {} строк ({r1}–{r2}): {} ненулевых, {} ошибок",
            band.row_count, band.nonzero_count, band.error_count
        )
    } else if band.nonzero_count > 0 {
        format!(
            "▸ Скрыто {} строк ({r1}–{r2}): {} ненулевых",
            band.row_count, band.nonzero_count
        )
    } else {
        format!(
            "▸ Скрыто {} строк ({r1}–{r2}): нулевые/пустые",
            band.row_count
        )
    }
}

/// Collect hidden row/col filters from the synced snapshot page's primary table block.
pub fn collect_sheet_hidden_filters(
    table: &SnapshotTable,
) -> (Vec<(usize, usize)>, BTreeSet<usize>) {
    let ranges: Vec<(usize, usize)> = table
        .hidden_bands
        .iter()
        .map(|b| (b.row_start, b.row_end))
        .collect();
    let cols: BTreeSet<usize> = table.hidden_cols.iter().copied().collect();
    (ranges, cols)
}

/// Render the column-letter header row for sparse table grids.
pub fn draw_table_col_header(ui: &mut Ui<'_>, page_cols: &[usize]) {
    if page_cols.is_empty() {
        return;
    }
    let p = studio_palette(ui.theme());
    ui.row().gap(CELL_GAP as u32).children(|ui| {
        ui.row()
            .w(ROW_GUTTER_W)
            .h(22)
            .px(4)
            .items_center()
            .bg(p.grid_hdr_bg)
            .border(1, p.grid_hdr_border)
            .children(|ui| {
                ui.text("№").text_size(10).muted();
            });
        for &vc in page_cols {
            let label = col_index_to_excel_letters(vc);
            ui.row()
                .w(CELL_W as u32)
                .h(22)
                .px(6)
                .items_center()
                .bg(p.grid_hdr_bg)
                .border(1, p.grid_hdr_border)
                .children(|ui| {
                    ui.text(label)
                        .text_size(10)
                        .font_semibold()
                        .text_color(p.grid_hdr_fg);
                });
        }
    });
}

/// Render the 1-based Excel row number gutter cell.
pub fn draw_row_number_gutter(ui: &mut Ui<'_>, row: usize) {
    let p = studio_palette(ui.theme());
    ui.row()
        .w(ROW_GUTTER_W)
        .px(4)
        .py(4)
        .items_center()
        .bg(p.gutter_bg)
        .border(1, p.gutter_border)
        .children(|ui| {
            ui.text(format_args!("{}", row + 1)).text_size(10).muted();
        });
}

/// Filter original sheet row/column indices against collapsed hidden bands and hidden columns.
pub fn filter_sheet_indices(
    sheet: &crate::spreadsheet::OriginalSheet,
    hid_ranges: &[(usize, usize)],
    hid_cols: &BTreeSet<usize>,
    filter_active: bool,
) -> (Vec<usize>, Vec<usize>) {
    let row_idxs: Vec<usize> = (0..sheet.rows.len())
        .filter(|&i| {
            if !filter_active {
                return true;
            }
            let abs_r = sheet.start_row as usize + i;
            !is_row_in_hidden_bands(abs_r, hid_ranges)
                && sheet.rows[i].iter().enumerate().any(|(ci, sc)| {
                    !hid_cols.contains(&(sheet.start_col as usize + ci))
                        && sc.kind != crate::spreadsheet::CellKind::Empty
                })
        })
        .collect();
    let max_cols = sheet.rows.iter().map(|r| r.len()).max().unwrap_or(0);
    let col_idxs: Vec<usize> = (0..max_cols)
        .filter(|&ci| !filter_active || !hid_cols.contains(&(sheet.start_col as usize + ci)))
        .collect();
    (row_idxs, col_idxs)
}

/// Return true if 0-based `row` falls inside any collapsed hidden band range.
pub fn is_row_in_hidden_bands(row: usize, ranges: &[(usize, usize)]) -> bool {
    ranges.iter().any(|&(lo, hi)| row >= lo && row <= hi)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::TableCell;

    fn make_cell(row: usize, col: usize, colspan: usize, text: &str) -> TableCell {
        TableCell {
            row,
            col,
            rowspan: 1,
            colspan,
            text: text.to_string(),
            critical: false,
            value_state: None,
            address_ref: None,
        }
    }

    #[test]
    fn renders_up_to_direct_limit_without_windowing() {
        assert_eq!(
            compute_visible_row_window(505, 0.0, 460.0),
            (0, 505, 0.0, 0.0)
        );
        assert_eq!(
            compute_visible_row_window(600, 1200.0, 460.0),
            (0, 600, 0.0, 0.0)
        );
    }

    #[test]
    fn windows_large_tables_with_accurate_spacers() {
        let (s0, e0, t0, b0) = compute_visible_row_window(5000, 0.0, 460.0);
        assert_eq!(s0, 0);
        assert!(e0 > 0 && e0 < 100);
        assert_eq!(t0, 0.0);
        assert!(b0 > 0.0);

        let mid_scroll = 2500.0 * WINDOW_EST_ROW_H;
        let (sm, em, tm, bm) = compute_visible_row_window(5000, mid_scroll, 460.0);
        assert!(sm > 2400 && sm < 2500);
        assert!(em > 2500 && em < 2600);
        assert_eq!(tm, sm as f32 * WINDOW_EST_ROW_H);
        assert_eq!(bm, (5000 - em) as f32 * WINDOW_EST_ROW_H);

        let end_scroll = 4990.0 * WINDOW_EST_ROW_H;
        let (se, ee, te, be) = compute_visible_row_window(5000, end_scroll, 460.0);
        assert_eq!(ee, 5000);
        assert!(se > 4900);
        assert_eq!(te, se as f32 * WINDOW_EST_ROW_H);
        assert_eq!(be, 0.0);
    }

    #[test]
    fn clamps_table_height_to_bounds() {
        assert_eq!(clamp_table_height(50.0), TABLE_MIN_H);
        assert_eq!(clamp_table_height(500.0), 500.0);
        assert_eq!(clamp_table_height(5000.0), TABLE_MAX_H);
    }

    #[test]
    fn computes_unclamped_colspan_width_within_col_end() {
        assert_eq!(compute_cell_width_px(0, 12, 12), (12 * 128 + 11 * 2) as u32);
        assert_eq!(compute_cell_width_px(0, 1, 12), 128);
        assert_eq!(compute_cell_width_px(1, 36, 2), 128);
        assert_eq!(compute_cell_width_px(2, 6, 5), (3 * 128 + 2 * 2) as u32);
    }

    #[test]
    fn formats_row_as_tsv_preserving_interior_empties() {
        let table = SnapshotTable {
            rows: 3,
            cols: 5,
            cells: vec![
                make_cell(1, 0, 1, "Акт 1"),
                make_cell(1, 2, 1, "106,819"),
                make_cell(1, 3, 1, "тыс. руб."),
                make_cell(2, 0, 1, "other"),
            ],
            hidden_bands: vec![],
            hidden_cols: vec![],
            hidden_col_cell_count: 0,
            print_area: None,
            source_rows: None,
            source_cols: None,
        };
        assert_eq!(
            format_table_row_tsv(&table, 1),
            "Акт 1\t\t106,819\tтыс. руб."
        );
        assert_eq!(format_table_row_tsv(&table, 0), "");
    }

    #[test]
    fn interleaves_hidden_bands_and_computes_sparse_colspan() {
        let table = SnapshotTable {
            rows: 740,
            cols: 14,
            cells: vec![
                make_cell(11, 0, 1, "Шапка"),
                make_cell(25, 0, 1, "Фасад"),
                make_cell(34, 0, 1, "ИТОГО"),
                make_cell(735, 3, 1, "Примечание"),
            ],
            hidden_bands: vec![
                HiddenBand {
                    row_start: 12,
                    row_end: 24,
                    row_count: 13,
                    cell_count: 20,
                    nonzero_count: 0,
                    error_count: 0,
                    kind: "hidden_noise".into(),
                },
                HiddenBand {
                    row_start: 35,
                    row_end: 734,
                    row_count: 700,
                    cell_count: 5000,
                    nonzero_count: 0,
                    error_count: 616,
                    kind: "hidden_noise".into(),
                },
            ],
            hidden_cols: vec![1, 2, 11, 12, 13],
            hidden_col_cell_count: 10,
            print_area: Some("$A$1:$K$740".into()),
            source_rows: Some(8065),
            source_cols: Some(79),
        };
        let disp = build_sparse_display_rows(&table, None);
        assert_eq!(
            disp,
            vec![
                DisplayRow::Data(11),
                DisplayRow::Band(0),
                DisplayRow::Data(25),
                DisplayRow::Data(34),
                DisplayRow::Band(1),
                DisplayRow::Data(735),
            ]
        );
        let vis_cols = build_visible_cols(&table);
        assert_eq!(vis_cols, vec![0, 3, 4, 5, 6, 7, 8, 9, 10]);
        // A colspan=5 cell starting at col 0 covers orig cols 0..5 -> visible cols 0, 3, 4 => span=3.
        let (w, span) = compute_sparse_cell_width_px(0, 0, 5, &vis_cols);
        assert_eq!(span, 3);
        assert_eq!(w, (3 * CELL_W + 2 * CELL_GAP) as u32);
        assert!(format_hidden_band_label_ru(&table.hidden_bands[1]).contains("700 строк (36–735)"));
    }
}
