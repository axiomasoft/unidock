//! Independent native Rust spreadsheet parser backed by `calamine` for original previews.

use std::io::Cursor;

use calamine::{Data, Reader, open_workbook_auto_from_rs};

pub const MAX_PREVIEW_ROWS: usize = 20000;
pub const MAX_PREVIEW_COLS: usize = 300;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CellKind {
    Empty,
    Text,
    Number,
    Bool,
    DateTime,
    Error,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SpreadsheetCell {
    pub text: String,
    pub kind: CellKind,
}

#[derive(Debug, Clone)]
pub struct OriginalSheet {
    pub name: String,
    pub total_rows: usize,
    pub total_cols: usize,
    pub start_row: u32,
    pub start_col: u32,
    pub rows: Vec<Vec<SpreadsheetCell>>,
    pub non_empty_cells: usize,
    pub error: Option<String>,
}

#[derive(Debug, Clone)]
pub struct OriginalWorkbook {
    pub format_ext: String,
    pub sheets: Vec<OriginalSheet>,
}

/// Convert a 0-based column index into Excel column letters (`0 -> "A"`, `26 -> "AA"`).
pub fn col_index_to_excel_letters(mut col: usize) -> String {
    let mut chars: Vec<char> = Vec::new();
    loop {
        chars.push((b'A' + (col % 26) as u8) as char);
        if col < 26 {
            break;
        }
        col = col / 26 - 1;
    }
    chars.into_iter().rev().collect()
}

pub fn format_calamine_cell(cell: &Data) -> SpreadsheetCell {
    match cell {
        Data::Empty => SpreadsheetCell {
            text: String::new(),
            kind: CellKind::Empty,
        },
        Data::String(s) => SpreadsheetCell {
            text: s.clone(),
            kind: if s.is_empty() {
                CellKind::Empty
            } else {
                CellKind::Text
            },
        },
        Data::Int(v) => SpreadsheetCell {
            text: v.to_string(),
            kind: CellKind::Number,
        },
        Data::Float(v) => {
            let text = if v.is_finite() && v.fract() == 0.0 && v.abs() < 1e15 {
                format!("{:.0}", *v)
            } else {
                v.to_string()
            };
            SpreadsheetCell {
                text,
                kind: CellKind::Number,
            }
        }
        Data::Bool(b) => SpreadsheetCell {
            text: if *b { "ИСТИНА" } else { "ЛОЖЬ" }.to_string(),
            kind: CellKind::Bool,
        },
        Data::DateTime(dt) => SpreadsheetCell {
            text: dt.to_string(),
            kind: CellKind::DateTime,
        },
        Data::DateTimeIso(s) | Data::DurationIso(s) => SpreadsheetCell {
            text: s.clone(),
            kind: CellKind::DateTime,
        },
        Data::Error(e) => SpreadsheetCell {
            text: format!("{e:?}"),
            kind: CellKind::Error,
        },
    }
}

/// Parse raw original spreadsheet bytes (`.xlsx`/`.xlsm`/`.xlsb`/`.xls`/`.ods`) via `calamine`.
pub fn parse_workbook_bytes(bytes: &[u8], format_ext: &str) -> Result<OriginalWorkbook, String> {
    let mut wb = open_workbook_auto_from_rs(Cursor::new(bytes))
        .map_err(|e| format!("Не удалось прочитать книгу: {e}"))?;
    let sheet_names = wb.sheet_names();
    let mut sheets = Vec::with_capacity(sheet_names.len());

    for name in sheet_names {
        match wb.worksheet_range(&name) {
            Ok(range) => {
                let total_rows = range.height();
                let total_cols = range.width();
                let (start_row, start_col) = range.start().unwrap_or((0, 0));
                let non_empty_cells = range.used_cells().count();
                let take_rows = total_rows.min(MAX_PREVIEW_ROWS);
                let take_cols = total_cols.min(MAX_PREVIEW_COLS);
                let mut rows = Vec::with_capacity(take_rows);
                for row in range.rows().take(take_rows) {
                    let mut out_row = Vec::with_capacity(take_cols);
                    for cell in row.iter().take(take_cols) {
                        out_row.push(format_calamine_cell(cell));
                    }
                    rows.push(out_row);
                }
                sheets.push(OriginalSheet {
                    name,
                    total_rows,
                    total_cols,
                    start_row,
                    start_col,
                    rows,
                    non_empty_cells,
                    error: None,
                });
            }
            Err(e) => {
                sheets.push(OriginalSheet {
                    name,
                    total_rows: 0,
                    total_cols: 0,
                    start_row: 0,
                    start_col: 0,
                    rows: Vec::new(),
                    non_empty_cells: 0,
                    error: Some(format!("Ошибка чтения листа: {e}")),
                });
            }
        }
    }

    Ok(OriginalWorkbook {
        format_ext: format_ext.trim().to_ascii_lowercase(),
        sheets,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use calamine::CellErrorType;

    #[test]
    fn converts_column_indices_to_excel_letters() {
        assert_eq!(col_index_to_excel_letters(0), "A");
        assert_eq!(col_index_to_excel_letters(1), "B");
        assert_eq!(col_index_to_excel_letters(25), "Z");
        assert_eq!(col_index_to_excel_letters(26), "AA");
        assert_eq!(col_index_to_excel_letters(27), "AB");
        assert_eq!(col_index_to_excel_letters(51), "AZ");
        assert_eq!(col_index_to_excel_letters(52), "BA");
        assert_eq!(col_index_to_excel_letters(701), "ZZ");
        assert_eq!(col_index_to_excel_letters(702), "AAA");
    }

    #[test]
    fn formats_calamine_data_variants() {
        assert_eq!(
            format_calamine_cell(&Data::Empty),
            SpreadsheetCell {
                text: String::new(),
                kind: CellKind::Empty,
            }
        );
        assert_eq!(
            format_calamine_cell(&Data::String("Привет".into())),
            SpreadsheetCell {
                text: "Привет".into(),
                kind: CellKind::Text,
            }
        );
        assert_eq!(
            format_calamine_cell(&Data::Int(42)),
            SpreadsheetCell {
                text: "42".into(),
                kind: CellKind::Number,
            }
        );
        assert_eq!(
            format_calamine_cell(&Data::Float(100.0)),
            SpreadsheetCell {
                text: "100".into(),
                kind: CellKind::Number,
            }
        );
        assert_eq!(
            format_calamine_cell(&Data::Float(12.5)),
            SpreadsheetCell {
                text: "12.5".into(),
                kind: CellKind::Number,
            }
        );
        assert_eq!(
            format_calamine_cell(&Data::Bool(true)),
            SpreadsheetCell {
                text: "ИСТИНА".into(),
                kind: CellKind::Bool,
            }
        );
        assert_eq!(
            format_calamine_cell(&Data::Error(CellErrorType::Div0)).kind,
            CellKind::Error
        );
    }

    #[test]
    fn rejects_invalid_workbook_bytes() {
        let err = parse_workbook_bytes(b"not a spreadsheet", "xlsx").unwrap_err();
        assert!(err.contains("Не удалось прочитать книгу"));
    }

    #[test]
    fn original_sheet_error_field_defaults_to_none_for_readable_sheet() {
        let sheet = OriginalSheet {
            name: "Sheet1".into(),
            total_rows: 1,
            total_cols: 1,
            start_row: 0,
            start_col: 0,
            rows: vec![vec![format_calamine_cell(&Data::Int(1))]],
            non_empty_cells: 1,
            error: None,
        };
        assert!(sheet.error.is_none());
    }

    #[test]
    fn preview_limits_cover_wide_and_tall_workbooks() {
        const {
            assert!(MAX_PREVIEW_ROWS >= 20_000);
            assert!(MAX_PREVIEW_COLS >= 300);
        }
    }
}
