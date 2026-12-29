//! Pure layout, viewport windowing, and clipboard helpers for the table grid.

use crate::api::SnapshotTable;

pub const CELL_W: usize = 128;
pub const CELL_GAP: usize = 2;
pub const TABLE_COLS_PER_PAGE: usize = 24;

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
        };
        assert_eq!(
            format_table_row_tsv(&table, 1),
            "Акт 1\t\t106,819\tтыс. руб."
        );
        assert_eq!(format_table_row_tsv(&table, 0), "");
    }
}
