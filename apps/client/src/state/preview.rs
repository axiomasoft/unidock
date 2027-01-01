//! Original preview state for hybrid Excel (`calamine`) and LibreOffice print rendering.

use std::collections::{BTreeSet, HashMap};

use crate::api::{HiddenRowsResponse, PreviewOverlayBox, PreviewOverlays, ReviewDocument};
use crate::spreadsheet::OriginalWorkbook;
use crate::state::{AppState, BackgroundWorker, WorkerCmd, is_spreadsheet_format};
use crate::views::table_grid_helpers::TABLE_COLS_PER_PAGE;
use crate::views::text_preview::OriginalTextPreview;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum DocViewMode {
    #[default]
    ByPrintPage,
    Unified,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum OfficePreviewMode {
    #[default]
    SpreadsheetGrid,
    LibreOfficePrint,
}

#[derive(Debug, Clone)]
pub struct OriginalPreviewState {
    pub office_mode: OfficePreviewMode,
    pub workbook: Option<OriginalWorkbook>,
    pub workbook_loading: bool,
    pub workbook_error: Option<String>,
    pub active_sheet: usize,
    pub sheet_scroll_y: f32,
    pub sheet_col_page: usize,
    pub table_col_pages: HashMap<String, usize>,
    pub table_heights: HashMap<String, f32>,
    pub resizing_table: Option<(String, f32, f32)>,
    pub table_scroll_y: HashMap<String, f32>,
    pub pending_table_scroll_row: Option<(String, usize)>,
    pub pending_sheet_scroll_row: Option<usize>,
    pub text_preview: Option<OriginalTextPreview>,
    pub text_loading: bool,
    pub text_error: Option<String>,
    pub text_line_page: usize,
    pub print_page_no: usize,
    pub print_total_pages: Option<usize>,
    pub print_overlays: Option<PreviewOverlays>,
    pub overlays_loading: bool,
    pub doc_view_mode: DocViewMode,
    pub show_hidden_blocks: bool,
    pub show_hidden_in_sheet: bool,
    pub expanded_hidden_bands: HashMap<String, HiddenRowsResponse>,
    pub open_hidden_bands: BTreeSet<String>,
    pub loading_hidden_bands: BTreeSet<String>,
    pub left_hovered_cell: Option<(usize, usize)>,
    pub right_hovered_cell: Option<(usize, usize)>,
    pub selected_cell: Option<(usize, usize)>,
}

impl Default for OriginalPreviewState {
    fn default() -> Self {
        Self {
            office_mode: OfficePreviewMode::SpreadsheetGrid,
            workbook: None,
            workbook_loading: false,
            workbook_error: None,
            active_sheet: 0,
            sheet_scroll_y: 0.0,
            sheet_col_page: 0,
            table_col_pages: HashMap::new(),
            table_heights: HashMap::new(),
            resizing_table: None,
            table_scroll_y: HashMap::new(),
            pending_table_scroll_row: None,
            pending_sheet_scroll_row: None,
            text_preview: None,
            text_loading: false,
            text_error: None,
            text_line_page: 0,
            print_page_no: 1,
            print_total_pages: None,
            print_overlays: None,
            overlays_loading: false,
            doc_view_mode: DocViewMode::ByPrintPage,
            show_hidden_blocks: false,
            show_hidden_in_sheet: false,
            expanded_hidden_bands: HashMap::new(),
            open_hidden_bands: BTreeSet::new(),
            loading_hidden_bands: BTreeSet::new(),
            left_hovered_cell: None,
            right_hovered_cell: None,
            selected_cell: None,
        }
    }
}

pub fn is_calamine_spreadsheet(fmt: &str) -> bool {
    matches!(
        fmt.trim().to_ascii_lowercase().as_str(),
        "xlsx" | "xlsm" | "xlsb" | "xls" | "ods"
    )
}

pub fn is_calamine_spreadsheet_doc(doc: &ReviewDocument) -> bool {
    is_calamine_spreadsheet(&doc.format)
        || doc
            .snapshot
            .provenance
            .model
            .as_deref()
            .is_some_and(is_calamine_spreadsheet)
}

pub fn is_spreadsheet_doc(doc: &ReviewDocument) -> bool {
    is_spreadsheet_format(&doc.format)
        || doc
            .snapshot
            .provenance
            .model
            .as_deref()
            .is_some_and(is_spreadsheet_format)
}

pub fn is_libreoffice_renderable(fmt: &str) -> bool {
    matches!(
        fmt.trim().to_ascii_lowercase().as_str(),
        "xlsx" | "xlsm" | "xlsb" | "xls" | "ods" | "docx" | "doc" | "rtf"
    )
}

impl AppState {
    pub fn reset_original_preview(&mut self) {
        self.orig_preview = OriginalPreviewState::default();
    }

    pub fn is_libreoffice_print_active(&self) -> bool {
        let Some(doc) = self.active_doc.as_ref() else {
            return false;
        };
        doc.has_original
            && !doc.is_visual
            && is_libreoffice_renderable(&doc.format)
            && self.orig_preview.office_mode == OfficePreviewMode::LibreOfficePrint
    }

    pub fn uses_visual_canvas(&self) -> bool {
        let Some(doc) = self.active_doc.as_ref() else {
            return false;
        };
        if !doc.has_original {
            return false;
        }
        doc.is_visual
            || (is_libreoffice_renderable(&doc.format)
                && self.orig_preview.office_mode == OfficePreviewMode::LibreOfficePrint)
    }

    pub fn request_current_visual_render(&mut self, worker: &BackgroundWorker) {
        let Some(doc_id) = self.selected_doc_id.clone() else {
            return;
        };
        let page_no = if self.is_libreoffice_print_active() {
            self.orig_preview.print_page_no
        } else {
            self.page_no
        };
        self.render_loading = true;
        worker.send(WorkerCmd::RenderPage {
            doc_id,
            page_no,
            dpi: self.render_dpi,
        });
    }

    pub fn switch_office_preview_mode(
        &mut self,
        mode: OfficePreviewMode,
        worker: &BackgroundWorker,
    ) {
        if self.orig_preview.office_mode == mode {
            return;
        }
        self.orig_preview.office_mode = mode;
        let Some(doc) = self.active_doc.as_ref() else {
            return;
        };
        if !doc.has_original {
            return;
        }
        let doc_id = doc.doc_id.clone();
        let format_ext = if is_calamine_spreadsheet(&doc.format) {
            doc.format.clone()
        } else {
            doc.snapshot
                .provenance
                .model
                .clone()
                .unwrap_or_else(|| doc.format.clone())
        };
        let is_sheet = is_calamine_spreadsheet_doc(doc);
        match mode {
            OfficePreviewMode::SpreadsheetGrid => {
                if is_sheet
                    && self.orig_preview.workbook.is_none()
                    && !self.orig_preview.workbook_loading
                {
                    self.orig_preview.workbook_loading = true;
                    self.orig_preview.workbook_error = None;
                    worker.send(WorkerCmd::LoadOriginalWorkbook { doc_id, format_ext });
                }
            }
            OfficePreviewMode::LibreOfficePrint => {
                self.viewport.reset_fit();
                if self.orig_preview.print_overlays.is_none() && !self.orig_preview.overlays_loading
                {
                    self.orig_preview.overlays_loading = true;
                    worker.send(WorkerCmd::LoadPreviewOverlays {
                        doc_id: doc_id.clone(),
                    });
                }
                if self.page_bitmap.is_none() && !self.render_loading {
                    self.orig_preview.print_page_no = self.orig_preview.print_page_no.max(1);
                    self.render_loading = true;
                    self.render_error = None;
                    worker.send(WorkerCmd::RenderPage {
                        doc_id,
                        page_no: self.orig_preview.print_page_no,
                        dpi: self.render_dpi,
                    });
                }
            }
        }
    }

    pub fn change_print_page(&mut self, delta: isize, worker: &BackgroundWorker) {
        let max_pages = self.orig_preview.print_total_pages.unwrap_or(1).max(1);
        let next = (self.orig_preview.print_page_no as isize + delta).clamp(1, max_pages as isize)
            as usize;
        if next == self.orig_preview.print_page_no {
            return;
        }
        self.orig_preview.print_page_no = next;
        if let Some(id) = self.selected_doc_id.clone() {
            self.render_loading = true;
            self.render_error = None;
            worker.send(WorkerCmd::RenderPage {
                doc_id: id,
                page_no: next,
                dpi: self.render_dpi,
            });
        }
        self.viewport.bump();
    }

    pub fn active_canvas_overlays(&self) -> Option<(f64, f64, Vec<PreviewOverlayBox>)> {
        let doc = self.active_doc.as_ref()?;
        if doc.is_visual {
            let pg = self.active_page()?;
            let boxes = pg
                .blocks
                .iter()
                .map(|b| PreviewOverlayBox {
                    block_id: b.block_id.clone(),
                    snapshot_page: pg.page,
                    row: None,
                    role: b.role.clone(),
                    criticality: b.criticality.clone(),
                    value_state: b.value_state.clone(),
                    bbox: b.bbox,
                })
                .collect();
            return Some((pg.width_mpt, pg.height_mpt, boxes));
        }
        if self.is_libreoffice_print_active() {
            let ov = self.orig_preview.print_overlays.as_ref()?;
            let pg = ov
                .pages
                .iter()
                .find(|p| p.page == self.orig_preview.print_page_no)?;
            return Some((pg.width_mpt, pg.height_mpt, pg.boxes.clone()));
        }
        None
    }

    pub fn has_canvas_overlays(&self) -> bool {
        let Some(doc) = self.active_doc.as_ref() else {
            return false;
        };
        doc.is_visual
            || (self.is_libreoffice_print_active() && self.orig_preview.print_overlays.is_some())
    }

    pub fn active_print_page_block_rows(&self) -> Option<HashMap<String, Option<BTreeSet<usize>>>> {
        if !self.is_libreoffice_print_active()
            || self.orig_preview.doc_view_mode != DocViewMode::ByPrintPage
        {
            return None;
        }
        let ov = self.orig_preview.print_overlays.as_ref()?;
        let pg = ov
            .pages
            .iter()
            .find(|p| p.page == self.orig_preview.print_page_no)?;
        let mut map: HashMap<String, Option<BTreeSet<usize>>> = HashMap::new();
        for bx in &pg.boxes {
            match bx.row {
                Some(r) => {
                    let entry = map
                        .entry(bx.block_id.clone())
                        .or_insert_with(|| Some(BTreeSet::new()));
                    if let Some(set) = entry.as_mut() {
                        set.insert(r);
                    }
                }
                None => {
                    map.insert(bx.block_id.clone(), None);
                }
            }
        }
        Some(map)
    }

    pub fn jump_to_block_row_print_page(
        &mut self,
        block_id: &str,
        row: Option<usize>,
        worker: &BackgroundWorker,
    ) {
        if !self.is_libreoffice_print_active() {
            return;
        }
        let target_page = self.orig_preview.print_overlays.as_ref().and_then(|ov| {
            let cur = self.orig_preview.print_page_no;
            let matches_box =
                |b: &PreviewOverlayBox| b.block_id == block_id && (row.is_none() || b.row == row);
            if ov
                .pages
                .iter()
                .any(|p| p.page == cur && p.boxes.iter().any(matches_box))
            {
                return None;
            }
            ov.pages
                .iter()
                .find(|p| p.boxes.iter().any(matches_box))
                .or_else(|| {
                    ov.pages
                        .iter()
                        .find(|p| p.boxes.iter().any(|b| b.block_id == block_id))
                })
                .map(|p| p.page)
        });
        if let Some(pno) = target_page {
            self.orig_preview.print_page_no = pno;
            if let Some(id) = self.selected_doc_id.clone() {
                self.render_loading = true;
                self.render_error = None;
                worker.send(WorkerCmd::RenderPage {
                    doc_id: id,
                    page_no: pno,
                    dpi: self.render_dpi,
                });
            }
            self.viewport.bump();
        }
    }

    pub fn jump_to_block_print_page(&mut self, block_id: &str, worker: &BackgroundWorker) {
        self.jump_to_block_row_print_page(block_id, None, worker);
    }

    pub fn active_hovered_cell(&self) -> Option<(usize, usize)> {
        self.orig_preview
            .left_hovered_cell
            .or(self.orig_preview.right_hovered_cell)
    }

    pub fn sync_sheet_to_snapshot_page(&mut self, sheet_idx: usize) {
        let Some(doc) = self.active_doc.as_ref() else {
            return;
        };
        let target_page = sheet_idx + 1;
        if doc.snapshot.pages.iter().any(|p| p.page == target_page) {
            self.block_edit = None;
            self.cell_edit = None;
            self.page_no = target_page;
            self.orig_preview.sheet_scroll_y = 0.0;
            self.orig_preview.sheet_col_page = 0;
            self.orig_preview.table_col_pages.clear();
            self.orig_preview.table_scroll_y.clear();
            self.orig_preview.pending_table_scroll_row = None;
            self.orig_preview.pending_sheet_scroll_row = None;
            self.orig_preview.resizing_table = None;
            self.orig_preview.left_hovered_cell = None;
            self.orig_preview.right_hovered_cell = None;
            self.orig_preview.selected_cell = None;
            self.orig_preview.expanded_hidden_bands.clear();
            self.orig_preview.open_hidden_bands.clear();
            self.orig_preview.loading_hidden_bands.clear();
        }
    }

    pub fn select_matching_snapshot_cell(&mut self, row: usize, col: usize) {
        let found = self.active_page().and_then(|pg| {
            pg.blocks.iter().find_map(|blk| {
                let tbl = blk.table.as_ref()?;
                let cell = tbl.cells.iter().find(|c| c.row == row && c.col == col)?;
                Some((blk.block_id.clone(), cell.clone()))
            })
        });
        self.orig_preview.selected_cell = Some((row, col));
        if let Some((bid, cell)) = found {
            self.orig_preview.pending_table_scroll_row = Some((bid.clone(), row));
            self.orig_preview
                .table_col_pages
                .insert(bid.clone(), col / TABLE_COLS_PER_PAGE);
            self.select_cell(&bid, &cell);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classifies_spreadsheet_and_libreoffice_formats() {
        for ext in ["xlsx", "XLSM", "xlsb", "xls", "ods"] {
            assert!(is_calamine_spreadsheet(ext));
            assert!(is_libreoffice_renderable(ext));
        }
        for ext in ["docx", "DOC", "rtf"] {
            assert!(!is_calamine_spreadsheet(ext));
            assert!(is_libreoffice_renderable(ext));
        }
        for ext in ["pdf", "jpg", "png", "txt", "zip", "bin"] {
            assert!(!is_calamine_spreadsheet(ext));
            assert!(!is_libreoffice_renderable(ext));
        }
        let disguised = crate::api::ReviewDocument {
            revision: String::new(),
            schema: "review-document/1".into(),
            doc_id: "EST-DOC-LSR-001".into(),
            group: "estimates".into(),
            format: "doc".into(),
            has_original: true,
            original_path: Some("/tmp/EST-DOC-LSR-001.doc".into()),
            is_visual: false,
            snapshot: crate::api::ReferenceSnapshot {
                schema: "reference-snapshot/1".into(),
                snapshot_id: "EST-DOC-LSR-001".into(),
                source_sha: String::new(),
                family_id: "fam".into(),
                cohort: "validation".into(),
                status: "silver".into(),
                provenance: crate::api::SnapshotProvenance {
                    generator: "reader-worker/1".into(),
                    model: Some("xls".into()),
                    reviewer: None,
                    reviewed_at: None,
                    human_verified: false,
                    review_notes: None,
                    discrepancies: vec![],
                },
                pages: vec![],
                global_modifiers: vec![],
            },
        };
        assert!(is_calamine_spreadsheet_doc(&disguised));
        assert!(is_spreadsheet_doc(&disguised));
    }
}
