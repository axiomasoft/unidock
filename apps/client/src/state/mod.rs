//! Unified client state shared across all views and synchronized with `BackgroundWorker`.

pub mod events;
pub mod viewport;
pub mod worker;

use std::path::PathBuf;

use cpui::Bitmap;

use crate::api::{
    AuditRow, AuditSummary, BenchmarkMatrixView, ProvidersView, ReviewDocument, ReviewListItem,
    SnapshotBlock, SnapshotPage, TableCell, TrainingStatusView,
};
pub use viewport::ViewportState;
pub use worker::{BackgroundWorker, WorkerCmd, WorkerEvent};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NavTab {
    Review,
    Providers,
    Benchmarks,
    Audit,
    Training,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StatusFilter {
    All,
    Silver,
    GoldVerified,
    Disputed,
}

impl StatusFilter {
    pub fn matches(self, status: &str) -> bool {
        match self {
            Self::All => true,
            Self::Silver => status == "silver",
            Self::GoldVerified => status == "gold_verified",
            Self::Disputed => status == "disputed",
        }
    }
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
    pub banner_info: Option<String>,
    pub banner_error: Option<String>,
    pub last_saved_notice: Option<String>,

    // Review list & filters
    pub docs: Vec<ReviewListItem>,
    pub approved_count: usize,
    pub search_query: String,
    pub status_filter: StatusFilter,
    pub format_filter: String,
    pub list_loading: bool,

    // Active document & page render
    pub selected_doc_id: Option<String>,
    pub active_doc: Option<ReviewDocument>,
    pub doc_loading: bool,
    pub page_no: usize,
    pub render_dpi: u16,
    pub page_bitmap: Option<Bitmap>,
    pub render_loading: bool,
    pub render_error: Option<String>,
    pub opening_original: bool,
    pub viewport: ViewportState,

    // Layout split sizes
    pub sidebar_width: f32,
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
    pub fn new(endpoint_label: String, reviewer: String, tmp_dir: PathBuf) -> Self {
        Self {
            tab: NavTab::Review,
            endpoint_label,
            reviewer,
            tmp_dir,
            banner_info: None,
            banner_error: None,
            last_saved_notice: None,
            docs: Vec::new(),
            approved_count: 0,
            search_query: String::new(),
            status_filter: StatusFilter::All,
            format_filter: String::new(),
            list_loading: false,
            selected_doc_id: None,
            active_doc: None,
            doc_loading: false,
            page_no: 1,
            render_dpi: 150,
            page_bitmap: None,
            render_loading: false,
            render_error: None,
            opening_original: false,
            viewport: ViewportState::default(),
            sidebar_width: 300.0,
            canvas_width: 560.0,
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
        let mut silver = 0;
        let mut gold = 0;
        let mut disputed = 0;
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

    pub fn audit_row_for(&self, doc_id: &str) -> Option<&AuditRow> {
        self.audit
            .as_ref()
            .filter(|a| a.available)
            .and_then(|a| a.rows.iter().find(|r| r.code == doc_id))
    }

    pub fn available_formats(&self) -> Vec<String> {
        let mut fmts: Vec<String> = self
            .docs
            .iter()
            .map(|d| d.format.to_ascii_lowercase())
            .filter(|f| !f.is_empty())
            .collect();
        fmts.sort();
        fmts.dedup();
        fmts
    }

    pub fn filtered_docs(&self) -> Vec<&ReviewListItem> {
        let q = self.search_query.trim().to_ascii_lowercase();
        let fmt = self.format_filter.trim().to_ascii_lowercase();
        self.docs
            .iter()
            .filter(|d| self.status_filter.matches(&d.status))
            .filter(|d| fmt.is_empty() || d.format.eq_ignore_ascii_case(&fmt))
            .filter(|d| {
                if q.is_empty() {
                    return true;
                }
                d.doc_id.to_ascii_lowercase().contains(&q)
                    || d.format.to_ascii_lowercase().contains(&q)
                    || d.family_id.to_ascii_lowercase().contains(&q)
                    || d.group.to_ascii_lowercase().contains(&q)
            })
            .collect()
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
        self.selected_doc_id = Some(doc_id.clone());
        self.page_no = 1;
        self.doc_loading = true;
        self.page_bitmap = None;
        self.render_error = None;
        self.block_edit = None;
        self.cell_edit = None;
        self.last_saved_notice = None;
        self.review_notes.clear();
        self.allow_with_discrepancies = false;
        worker.send(WorkerCmd::LoadDoc { doc_id });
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
        self.set_info("Все документы уже утверждены как gold_verified.");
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

    pub fn zoom_step(&mut self, factor: f32) {
        if let Some(rect) = self.viewport.last_canvas_rect
            && let Some(bm) = self.page_bitmap.as_ref()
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
        self.banner_info = None;
        self.banner_error = Some(msg.into());
    }

    pub fn set_info(&mut self, msg: impl Into<String>) {
        self.banner_error = None;
        self.banner_info = Some(msg.into());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn item(id: &str, status: &str, fmt: &str, fam: &str) -> ReviewListItem {
        ReviewListItem {
            doc_id: id.into(),
            group: "common".into(),
            format: fmt.into(),
            family_id: fam.into(),
            status: status.into(),
            human_verified: status == "gold_verified",
            reviewer: None,
            reviewed_at: None,
            generator: None,
            model: None,
            pages: 1,
            blocks: 1,
            gaps: 0,
            discrepancies: 0,
            source_sha: String::new(),
        }
    }

    #[test]
    fn computes_status_pdf_counts_and_filters() {
        let mut st = AppState::new(
            "http://127.0.0.1:8765".into(),
            "".into(),
            PathBuf::from("tmp"),
        );
        assert!(!st.has_reviewer());
        st.reviewer = "alice".into();
        assert!(st.has_reviewer());
        st.docs = vec![
            item("DOC-A", "silver", "pdf", "fam_1"),
            item("DOC-B", "gold_verified", "pdf", "fam_2"),
            item("DOC-C", "disputed", "xlsx", "fam_3"),
        ];
        assert_eq!(st.status_counts(), (3, 1, 1, 1));
        assert_eq!(st.pdf_counts(), (1, 2));
        st.status_filter = StatusFilter::Silver;
        assert_eq!(st.filtered_docs().len(), 1);
        st.status_filter = StatusFilter::All;
        st.format_filter = "pdf".into();
        assert_eq!(st.filtered_docs().len(), 2);
        st.search_query = "DOC-B".into();
        assert_eq!(st.filtered_docs()[0].doc_id, "DOC-B");
    }
}
