//! Unified client state shared across all views and synchronized with `BackgroundWorker`.

pub mod viewport;
pub mod worker;

use cpui::Bitmap;

use crate::api::{
    AuditSummary, BenchmarkMatrixView, ProvidersView, ReviewDocument, ReviewListItem,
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
    pub banner_info: Option<String>,
    pub banner_error: Option<String>,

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
    pub viewport: ViewportState,

    // Layout split sizes
    pub sidebar_width: f32,
    pub canvas_width: f32,

    // Review edit & sign-off buffers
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
    pub fn new(endpoint_label: String, reviewer: String) -> Self {
        Self {
            tab: NavTab::Review,
            endpoint_label,
            reviewer,
            banner_info: None,
            banner_error: None,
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
            viewport: ViewportState::default(),
            sidebar_width: 280.0,
            canvas_width: 560.0,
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

    pub fn apply_event(&mut self, evt: WorkerEvent, worker: &BackgroundWorker) {
        match evt {
            WorkerEvent::ListLoaded(res) => {
                self.list_loading = false;
                match res {
                    Ok(list) => {
                        self.approved_count = list.approved;
                        self.docs = list.documents;
                        if self.selected_doc_id.is_none()
                            && let Some(first) = self.docs.first()
                        {
                            let id = first.doc_id.clone();
                            self.selected_doc_id = Some(id.clone());
                            self.doc_loading = true;
                            worker.send(WorkerCmd::LoadDoc { doc_id: id });
                        }
                    }
                    Err(e) => self.set_error(format!("Load list failed: {e}")),
                }
            }
            WorkerEvent::DocLoaded { doc_id, result } => {
                if self.selected_doc_id.as_deref() != Some(doc_id.as_str()) {
                    return;
                }
                self.doc_loading = false;
                match result {
                    Ok(doc) => {
                        let first_page = doc.snapshot.pages.first().map(|p| p.page).unwrap_or(1);
                        let keep_page = doc.snapshot.pages.iter().any(|p| p.page == self.page_no);
                        if !keep_page {
                            self.page_no = first_page;
                        }
                        let is_visual = doc.is_visual && doc.has_original;
                        self.active_doc = Some(*doc);
                        self.render_error = None;
                        self.viewport.reset_fit();
                        self.block_edit = None;
                        self.cell_edit = None;
                        self.page_bitmap = None;
                        if is_visual {
                            self.render_loading = true;
                            worker.send(WorkerCmd::RenderPage {
                                doc_id,
                                page_no: self.page_no,
                                dpi: self.render_dpi,
                            });
                        }
                    }
                    Err(e) => self.set_error(format!("Load document failed: {e}")),
                }
            }
            WorkerEvent::PageRendered {
                doc_id,
                page_no,
                dpi,
                result,
            } => {
                if self.selected_doc_id.as_deref() != Some(doc_id.as_str())
                    || self.page_no != page_no
                    || self.render_dpi != dpi
                {
                    return;
                }
                self.render_loading = false;
                match result {
                    Ok(bitmap) => {
                        self.render_error = None;
                        self.page_bitmap = Some(bitmap);
                        self.viewport.bump();
                    }
                    Err(e) => {
                        self.page_bitmap = None;
                        self.render_error = Some(e);
                        self.viewport.bump();
                    }
                }
            }
            WorkerEvent::AmendmentsSaved { doc_id, result } => match result {
                Ok(res) => {
                    self.set_info(format!("Saved {} amendment(s) to {doc_id}", res.count));
                    self.doc_loading = true;
                    worker.send(WorkerCmd::LoadDoc { doc_id });
                    worker.send(WorkerCmd::LoadList);
                }
                Err(e) => self.set_error(format!("Save amendment failed: {e}")),
            },
            WorkerEvent::StatusUpdated { doc_id, result } => match result {
                Ok(res) => {
                    self.set_info(format!(
                        "{doc_id} -> {} (human_verified={}, reviewer={})",
                        res.status, res.human_verified, res.reviewer
                    ));
                    self.doc_loading = true;
                    worker.send(WorkerCmd::LoadDoc { doc_id });
                    worker.send(WorkerCmd::LoadList);
                    worker.send(WorkerCmd::LoadTraining);
                }
                Err(e) => self.set_error(format!("Status update failed: {e}")),
            },
            WorkerEvent::AuditLoaded(res) => match res {
                Ok(summary) => {
                    self.audit_error = None;
                    self.audit = Some(summary);
                }
                Err(e) => self.audit_error = Some(e),
            },
            WorkerEvent::ProvidersLoaded(res) | WorkerEvent::ProvidersUpdated(res) => match res {
                Ok(view) => {
                    self.providers_error = None;
                    self.providers = Some(view);
                    worker.send(WorkerCmd::LoadMatrix);
                }
                Err(e) => {
                    self.providers_error = Some(e.clone());
                    self.set_error(format!("Providers API: {e}"));
                }
            },
            WorkerEvent::MatrixLoaded(res) => match res {
                Ok(view) => {
                    self.matrix_error = None;
                    self.matrix = Some(view);
                }
                Err(e) => self.matrix_error = Some(e),
            },
            WorkerEvent::TrainingLoaded(res) => match res {
                Ok(view) => {
                    self.training_error = None;
                    self.training = Some(view);
                }
                Err(e) => self.training_error = Some(e),
            },
        }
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
    fn filters_documents_and_requires_reviewer() {
        let mut st = AppState::new("http://127.0.0.1:8765".into(), "  ".into());
        assert!(!st.has_reviewer());
        st.reviewer = "alice".into();
        assert!(st.has_reviewer());

        st.docs = vec![
            item("DOC-A", "silver", "pdf", "fam_1"),
            item("DOC-B", "gold_verified", "xlsx", "fam_2"),
            item("DOC-C", "disputed", "pdf", "fam_3"),
        ];
        st.status_filter = StatusFilter::Silver;
        assert_eq!(st.filtered_docs().len(), 1);
        st.status_filter = StatusFilter::All;
        st.format_filter = "pdf".into();
        assert_eq!(st.filtered_docs().len(), 2);
        st.search_query = "fam_3".into();
        assert_eq!(st.filtered_docs()[0].doc_id, "DOC-C");
    }
}
