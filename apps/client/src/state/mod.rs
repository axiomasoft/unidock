//! Unified client state shared across all views and synchronized with `BackgroundWorker`.

pub mod events;
pub mod filters;
pub mod preview;
pub mod viewport;
pub mod worker;

use std::path::PathBuf;

use cpui::Bitmap;

use crate::api::{
    AmendmentRequest, AuditSummary, BenchmarkMatrixView, ProvidersView, ReviewDocument,
    ReviewListItem, SnapshotBlock, SnapshotPage, StatusRequest, TableCell, TrainingStatusView,
};
use crate::settings::StudioSettings;
pub use filters::{
    PendingReviewerAction, PendingToast, ReviewScreen, StatusFilter, ToastKind, doc_title_display,
    format_audit_reason_ru, format_discrepancy_ru, is_spreadsheet_format,
};
pub use preview::{
    DocViewMode, OfficePreviewMode, OriginalPreviewState, is_calamine_spreadsheet,
    is_calamine_spreadsheet_doc, is_libreoffice_renderable, is_spreadsheet_doc,
};
pub use viewport::{ViewportState, rotate_bitmap_cw};
pub use worker::{BackgroundWorker, WorkerCmd, WorkerEvent};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NavTab {
    Review,
    Providers,
    Benchmarks,
    Audit,
    Training,
    Settings,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InspectorMode {
    Readable,
    Edit,
}

#[derive(Debug, Clone)]
pub struct BlockEditBuffer {
    pub block_id: String,
    pub text: String,
    pub role: String,
    pub visibility: String,
    pub value_state: String,
}

#[derive(Debug, Clone)]
pub struct CellEditBuffer {
    pub block_id: String,
    pub row: usize,
    pub col: usize,
    pub text: String,
    pub value_state: String,
}

pub struct AppState {
    pub tab: NavTab,
    pub endpoint_label: String,
    pub reviewer: String,
    pub tmp_dir: PathBuf,
    pub settings: StudioSettings,
    pub settings_path: Option<PathBuf>,
    pub pending_toasts: Vec<PendingToast>,

    // Review list & filters
    pub review_screen: ReviewScreen,
    pub docs: Vec<ReviewListItem>,
    pub approved_count: usize,
    pub search_query: String,
    pub status_filter: StatusFilter,
    pub format_filter: String,
    pub list_loading: bool,

    // Reviewer prompt modal (unobtrusive, opened on demand)
    pub reviewer_draft: String,
    pub open_reviewer_dialog: bool,
    pub pending_reviewer_action: Option<PendingReviewerAction>,

    // Active document & page render
    pub selected_doc_id: Option<String>,
    pub active_doc: Option<ReviewDocument>,
    pub doc_loading: bool,
    pub page_no: usize,
    pub render_dpi: u16,
    pub page_bitmap: Option<Bitmap>,
    pub rotated_bitmap: Option<(u16, Bitmap)>,
    pub render_loading: bool,
    pub render_error: Option<String>,
    pub orig_preview: OriginalPreviewState,
    pub opening_original: bool,
    pub viewport: ViewportState,

    // Layout split size for Detail view
    pub canvas_width: f32,

    // Review inspector mode, edits & sign-off buffers
    pub inspector_mode: InspectorMode,
    pub review_notes: String,
    pub allow_with_discrepancies: bool,
    pub block_edit: Option<BlockEditBuffer>,
    pub cell_edit: Option<CellEditBuffer>,

    // Control screens state
    pub audit: Option<AuditSummary>,
    pub audit_error: Option<String>,
    pub audit_failed_only: bool,
    pub providers: Option<ProvidersView>,
    pub providers_error: Option<String>,
    pub matrix: Option<BenchmarkMatrixView>,
    pub matrix_error: Option<String>,
    pub training: Option<TrainingStatusView>,
    pub training_error: Option<String>,
}

impl AppState {
    pub fn new(
        endpoint_label: String,
        reviewer: String,
        tmp_dir: PathBuf,
        settings: StudioSettings,
        settings_path: Option<PathBuf>,
    ) -> Self {
        Self {
            tab: NavTab::Review,
            review_screen: ReviewScreen::List,
            endpoint_label,
            reviewer_draft: reviewer.clone(),
            reviewer,
            tmp_dir,
            settings,
            settings_path,
            pending_toasts: Vec::new(),
            docs: Vec::new(),
            approved_count: 0,
            search_query: String::new(),
            status_filter: StatusFilter::All,
            format_filter: String::new(),
            list_loading: false,
            open_reviewer_dialog: false,
            pending_reviewer_action: None,
            selected_doc_id: None,
            active_doc: None,
            doc_loading: false,
            page_no: 1,
            render_dpi: 150,
            page_bitmap: None,
            rotated_bitmap: None,
            render_loading: false,
            render_error: None,
            orig_preview: OriginalPreviewState::default(),
            opening_original: false,
            viewport: ViewportState::default(),
            canvas_width: 680.0,
            inspector_mode: InspectorMode::Readable,
            review_notes: String::new(),
            allow_with_discrepancies: false,
            block_edit: None,
            cell_edit: None,
            audit: None,
            audit_error: None,
            audit_failed_only: false,
            providers: None,
            providers_error: None,
            matrix: None,
            matrix_error: None,
            training: None,
            training_error: None,
        }
    }

    pub fn has_reviewer(&self) -> bool {
        !self.reviewer.trim().is_empty()
    }

    pub fn status_counts(&self) -> (usize, usize, usize, usize) {
        let (mut silver, mut gold, mut disputed) = (0, 0, 0);
        for d in &self.docs {
            match d.status.as_str() {
                "gold_verified" => gold += 1,
                "disputed" => disputed += 1,
                _ => silver += 1,
            }
        }
        (self.docs.len(), silver, gold, disputed)
    }

    pub fn pdf_counts(&self) -> (usize, usize) {
        let total = self
            .docs
            .iter()
            .filter(|d| d.format.eq_ignore_ascii_case("pdf"))
            .count();
        let gold = self
            .docs
            .iter()
            .filter(|d| {
                d.format.eq_ignore_ascii_case("pdf")
                    && d.status == "gold_verified"
                    && d.human_verified
            })
            .count();
        (gold, total)
    }

    pub fn active_page(&self) -> Option<&SnapshotPage> {
        let doc = self.active_doc.as_ref()?;
        doc.snapshot.pages.iter().find(|p| p.page == self.page_no)
    }

    pub fn total_pages(&self) -> usize {
        self.active_doc
            .as_ref()
            .map(|d| d.snapshot.pages.len())
            .unwrap_or(0)
    }

    pub fn open_doc(&mut self, doc_id: String, worker: &BackgroundWorker) {
        self.review_screen = ReviewScreen::Detail;
        self.selected_doc_id = Some(doc_id.clone());
        self.page_no = 1;
        self.doc_loading = true;
        self.page_bitmap = None;
        self.rotated_bitmap = None;
        self.viewport.rotation_cw = 0;
        self.render_error = None;
        self.reset_original_preview();
        self.block_edit = None;
        self.cell_edit = None;
        self.review_notes.clear();
        self.allow_with_discrepancies = false;
        worker.send(WorkerCmd::LoadDoc { doc_id });
    }

    pub fn back_to_list(&mut self) {
        self.review_screen = ReviewScreen::List;
    }

    pub fn request_status(
        &mut self,
        doc_id: String,
        mut req: StatusRequest,
        worker: &BackgroundWorker,
    ) {
        if self.has_reviewer() {
            req.reviewer = self.reviewer.trim().to_string();
            worker.send(WorkerCmd::SetStatus { doc_id, req });
        } else {
            self.reviewer_draft = self.reviewer.clone();
            self.pending_reviewer_action = Some(PendingReviewerAction::SetStatus { doc_id, req });
            self.open_reviewer_dialog = true;
        }
    }

    pub fn request_amendments(
        &mut self,
        doc_id: String,
        mut req: AmendmentRequest,
        worker: &BackgroundWorker,
    ) {
        if self.has_reviewer() {
            req.reviewer = self.reviewer.trim().to_string();
            worker.send(WorkerCmd::SaveAmendments { doc_id, req });
        } else {
            self.reviewer_draft = self.reviewer.clone();
            self.pending_reviewer_action =
                Some(PendingReviewerAction::SaveAmendments { doc_id, req });
            self.open_reviewer_dialog = true;
        }
    }

    pub fn dispatch_pending_reviewer_action(&mut self, worker: &BackgroundWorker) {
        let Some(action) = self.pending_reviewer_action.take() else {
            return;
        };
        let rev = self.reviewer.trim().to_string();
        if rev.is_empty() {
            return;
        }
        match action {
            PendingReviewerAction::SetStatus { doc_id, mut req } => {
                req.reviewer = rev;
                worker.send(WorkerCmd::SetStatus { doc_id, req });
            }
            PendingReviewerAction::SaveAmendments { doc_id, mut req } => {
                req.reviewer = rev;
                worker.send(WorkerCmd::SaveAmendments { doc_id, req });
            }
        }
    }

    pub fn select_adjacent_doc(&mut self, delta: isize, worker: &BackgroundWorker) {
        let ids: Vec<String> = self
            .filtered_docs()
            .into_iter()
            .map(|d| d.doc_id.clone())
            .collect();
        if ids.is_empty() {
            return;
        }
        let cur = self
            .selected_doc_id
            .as_deref()
            .and_then(|id| ids.iter().position(|x| x == id));
        let next_idx = match cur {
            Some(i) => {
                let len = ids.len() as isize;
                ((i as isize + delta).rem_euclid(len)) as usize
            }
            None => 0,
        };
        if self.selected_doc_id.as_deref() != Some(ids[next_idx].as_str()) {
            self.open_doc(ids[next_idx].clone(), worker);
        }
    }

    pub fn select_next_unverified(&mut self, worker: &BackgroundWorker) {
        let ids: Vec<(String, String)> = self
            .docs
            .iter()
            .map(|d| (d.doc_id.clone(), d.status.clone()))
            .collect();
        if ids.is_empty() {
            return;
        }
        let start = self
            .selected_doc_id
            .as_deref()
            .and_then(|cur| ids.iter().position(|(id, _)| id == cur))
            .map(|i| (i + 1) % ids.len())
            .unwrap_or(0);
        for offset in 0..ids.len() {
            let idx = (start + offset) % ids.len();
            if ids[idx].1 != "gold_verified" {
                self.open_doc(ids[idx].0.clone(), worker);
                return;
            }
        }
        self.set_info("Все документы уже утверждены как эталоны.");
    }

    pub fn change_page(&mut self, delta: isize, worker: &BackgroundWorker) {
        let total = self.total_pages();
        if total == 0 {
            return;
        }
        let next = (self.page_no as isize + delta).clamp(1, total as isize) as usize;
        if next == self.page_no {
            return;
        }
        self.page_no = next;
        self.block_edit = None;
        self.cell_edit = None;
        let visual = self
            .active_doc
            .as_ref()
            .is_some_and(|d| d.is_visual && d.has_original);
        if visual && let Some(id) = self.selected_doc_id.clone() {
            self.render_loading = true;
            worker.send(WorkerCmd::RenderPage {
                doc_id: id,
                page_no: self.page_no,
                dpi: self.render_dpi,
            });
        }
        self.viewport.bump();
    }

    pub fn display_bitmap(&self) -> Option<&Bitmap> {
        let rot = self.viewport.rotation_cw;
        if rot != 0
            && let Some((cached_rot, bm)) = self.rotated_bitmap.as_ref()
            && *cached_rot == rot
        {
            return Some(bm);
        }
        self.page_bitmap.as_ref()
    }

    pub fn sync_rotated_bitmap(&mut self) {
        let rot = self.viewport.rotation_cw;
        if rot == 0 {
            self.rotated_bitmap = None;
            return;
        }
        if self.rotated_bitmap.as_ref().is_some_and(|(r, _)| *r == rot) {
            return;
        }
        self.rotated_bitmap = self
            .page_bitmap
            .as_ref()
            .map(|bm| (rot, rotate_bitmap_cw(bm, rot)));
    }

    pub fn rotate_view(&mut self, delta_cw: i16) {
        self.viewport.rotate_by(delta_cw);
        self.sync_rotated_bitmap();
    }

    pub fn reset_rotation(&mut self) {
        self.viewport.set_rotation(0);
        self.rotated_bitmap = None;
    }

    pub fn zoom_step(&mut self, factor: f32) {
        if let Some(rect) = self.viewport.last_canvas_rect
            && let Some(bm) = self.display_bitmap()
        {
            let (w, h) = bm.size();
            let center = (rect.x + rect.w * 0.5, rect.y + rect.h * 0.5);
            self.viewport
                .zoom_at(rect, center, w as f32, h as f32, factor);
        }
    }

    pub fn request_open_original(&mut self, worker: &BackgroundWorker) {
        let Some(doc) = self.active_doc.as_ref() else {
            return;
        };
        if !doc.has_original {
            self.set_error("Оригинал файла недоступен на сервере.");
            return;
        }
        let ext = if doc.format.is_empty() {
            "bin"
        } else {
            doc.format.as_str()
        };
        self.opening_original = true;
        worker.send(WorkerCmd::OpenOriginal {
            doc_id: doc.doc_id.clone(),
            fallback_name: format!("{}.{ext}", doc.doc_id),
            tmp_dir: self.tmp_dir.clone(),
        });
    }

    pub fn select_block(&mut self, blk: &SnapshotBlock) {
        self.viewport.selected_block_id = Some(blk.block_id.clone());
        self.viewport.bump();
        self.block_edit = Some(BlockEditBuffer {
            block_id: blk.block_id.clone(),
            text: blk.text.clone(),
            role: blk.role.clone(),
            visibility: blk.visibility.clone(),
            value_state: blk.value_state.clone().unwrap_or_default(),
        });
        self.cell_edit = None;
    }

    pub fn select_block_by_id(&mut self, block_id: &str) {
        let found = self
            .active_page()
            .and_then(|p| p.blocks.iter().find(|b| b.block_id == block_id))
            .cloned();
        if let Some(blk) = found {
            self.select_block(&blk);
        }
    }

    pub fn select_cell(&mut self, block_id: &str, cell: &TableCell) {
        self.viewport.selected_block_id = Some(block_id.to_string());
        self.viewport.bump();
        self.cell_edit = Some(CellEditBuffer {
            block_id: block_id.to_string(),
            row: cell.row,
            col: cell.col,
            text: cell.text.clone(),
            value_state: cell.value_state.clone().unwrap_or_default(),
        });
    }

    pub fn set_error(&mut self, msg: impl Into<String>) {
        self.pending_toasts.push(PendingToast {
            kind: ToastKind::Error,
            message: msg.into(),
        });
    }
    pub fn set_info(&mut self, msg: impl Into<String>) {
        self.pending_toasts.push(PendingToast {
            kind: ToastKind::Success,
            message: msg.into(),
        });
    }
}
