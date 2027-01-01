//! Keep edits and deferred reviewer actions bound to the displayed snapshot.

use super::{AppState, BackgroundWorker, PendingReviewerAction, WorkerCmd};
use crate::api::{AmendmentRequest, StatusRequest};

impl AppState {
    pub fn has_unsaved_edits(&self) -> bool {
        let find = |id: &str| self.active_page()?.blocks.iter().find(|b| b.block_id == id);
        if let Some(buf) = &self.cell_edit {
            let cell = find(&buf.block_id)
                .and_then(|b| b.table.as_ref())
                .and_then(|t| {
                    t.cells
                        .iter()
                        .find(|c| (c.row, c.col) == (buf.row, buf.col))
                });
            return cell.is_none_or(|c| {
                buf.text != c.text
                    || buf.value_state != c.value_state.as_deref().unwrap_or_default()
            });
        }
        self.block_edit.as_ref().is_some_and(|buf| {
            find(&buf.block_id).is_none_or(|b| {
                buf.text != b.text
                    || buf.role != b.role
                    || buf.visibility != b.visibility
                    || buf.value_state != b.value_state.as_deref().unwrap_or_default()
            })
        })
    }

    pub(crate) fn block_dirty_transition(&mut self) -> bool {
        if self.has_unsaved_edits() {
            self.set_error("Сначала сохраните правки или закройте редактор без сохранения.");
            return true;
        }
        false
    }

    fn displayed(&mut self, doc_id: &str, revision: &str) -> bool {
        if !self.doc_loading
            && !revision.is_empty()
            && self.selected_doc_id.as_deref() == Some(doc_id)
            && self
                .active_doc
                .as_ref()
                .is_some_and(|d| d.doc_id == doc_id && d.revision == revision)
        {
            return true;
        }
        self.set_error("Откройте актуальную версию документа и сверьте изменения.");
        false
    }

    pub fn request_status(
        &mut self,
        doc_id: String,
        mut req: StatusRequest,
        worker: &BackgroundWorker,
    ) {
        if self.block_dirty_transition() || !self.displayed(&doc_id, &req.revision) {
            return;
        }
        if self.has_reviewer() {
            req.reviewer = self.reviewer.trim().to_string();
            self.doc_loading = true;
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
        if !self.displayed(&doc_id, &req.revision) {
            return;
        }
        if self.has_reviewer() {
            req.reviewer = self.reviewer.trim().to_string();
            self.doc_loading = true;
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
        if !self.has_reviewer() {
            return;
        }
        match action {
            PendingReviewerAction::SetStatus { doc_id, req } => {
                self.request_status(doc_id, req, worker)
            }
            PendingReviewerAction::SaveAmendments { doc_id, req } => {
                self.request_amendments(doc_id, req, worker)
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::ReviewDocument;
    use crate::settings::StudioSettings;

    #[test]
    fn only_a_clean_displayed_revision_may_be_confirmed() {
        let mut state = AppState::new(
            String::new(),
            "reviewer".into(),
            Default::default(),
            StudioSettings::default(),
            None,
        );
        let mut doc: ReviewDocument = serde_json::from_str(r#"{
            "schema":"review-document/1", "doc_id":"A", "format":"txt", "has_original":false, "is_visual":false,
            "snapshot":{"schema":"reference-snapshot/1","snapshot_id":"A","source_sha":"","family_id":"f",
            "cohort":"validation","status":"silver","provenance":{"generator":"test"},
            "pages":[{"page":1,"width_mpt":1,"height_mpt":1,"blocks":[
                {"block_id":"b","role":"table","bbox":[0,0,1,1],"text":"t","visibility":"visible","criticality":"normal",
                "table":{"rows":1,"cols":1,"cells":[{"row":0,"col":0,"text":"0"}]}}
            ]}]}}"#).unwrap();
        doc.revision = "current".into();
        let block = doc.snapshot.pages[0].blocks[0].clone();
        state.selected_doc_id = Some(doc.doc_id.clone());
        state.active_doc = Some(doc);
        assert!(state.displayed("A", "current"));
        assert!(!state.displayed("A", "old"));
        assert!(!state.displayed("B", "current"));
        state.select_block(&block);
        assert!(!state.has_unsaved_edits());
        state.block_edit.as_mut().unwrap().text.clear();
        assert!(state.block_dirty_transition());
        state.block_edit = None;
        state.select_cell("b", &block.table.unwrap().cells[0]);
        assert!(!state.has_unsaved_edits());
        state.cell_edit.as_mut().unwrap().value_state = "gap".into();
        assert!(state.block_dirty_transition());
    }
}
