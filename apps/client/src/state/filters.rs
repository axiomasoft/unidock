//! Master-Detail screen modes, status/format filters, reviewer queue, and Russian audit text.

use crate::api::{AmendmentRequest, AuditRow, ReviewListItem, StatusRequest};
use crate::state::AppState;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReviewScreen {
    List,
    Detail,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StatusFilter {
    All,
    Silver,
    FailedAudit,
    GoldVerified,
    Disputed,
}

impl StatusFilter {
    pub fn matches_item(self, status: &str, audit_failed: bool) -> bool {
        match self {
            Self::All => true,
            Self::Silver => status == "silver",
            Self::FailedAudit => audit_failed,
            Self::GoldVerified => status == "gold_verified",
            Self::Disputed => status == "disputed",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FormatGroupFilter {
    All,
    Pdf,
    Office,
    Other,
}

impl FormatGroupFilter {
    pub fn matches(self, fmt: &str) -> bool {
        let lower = fmt.trim().to_ascii_lowercase();
        match self {
            Self::All => true,
            Self::Pdf => lower == "pdf",
            Self::Office => is_office_format(&lower),
            Self::Other => lower != "pdf" && !is_office_format(&lower),
        }
    }
}

#[derive(Debug, Clone)]
pub enum PendingReviewerAction {
    SetStatus {
        doc_id: String,
        req: StatusRequest,
    },
    SaveAmendments {
        doc_id: String,
        req: AmendmentRequest,
    },
}

pub fn is_office_format(fmt: &str) -> bool {
    matches!(
        fmt.trim().to_ascii_lowercase().as_str(),
        "xlsx" | "xlsm" | "xlsb" | "xls" | "ods" | "docx" | "doc" | "rtf"
    )
}

pub fn is_spreadsheet_format(fmt: &str) -> bool {
    matches!(
        fmt.trim().to_ascii_lowercase().as_str(),
        "xlsx" | "xlsm" | "xlsb" | "xls" | "ods" | "csv"
    )
}

pub fn format_audit_reason_ru(row: &AuditRow) -> String {
    if row.passed {
        return "Проверка пройдена".into();
    }
    let mut parts: Vec<String> = Vec::new();
    if row.critical_mismatches > 0 {
        parts.push(format!("числа/поля: {}", row.critical_mismatches));
    }
    if row.topology_diffs > 0 {
        parts.push(format!("сетка таблиц: {}", row.topology_diffs));
    }
    if row.missing_blocks > 0 {
        parts.push(format!("пропущено блоков: {}", row.missing_blocks));
    }
    if row.extra_blocks > 0 {
        parts.push(format!("лишних блоков: {}", row.extra_blocks));
    }
    if !row.native_gaps.is_empty() {
        parts.push(format!("пропуски: {}", row.native_gaps.len()));
    }
    if parts.is_empty() {
        "Есть расхождения".into()
    } else {
        parts.join(" · ")
    }
}

pub fn doc_title_display(item: &ReviewListItem) -> String {
    let trimmed = item.title.trim();
    if !trimmed.is_empty() {
        return trimmed.to_string();
    }
    if !item.family_id.trim().is_empty() {
        return format!("Группа: {}", item.family_id.trim());
    }
    "—".into()
}

impl AppState {
    pub fn audit_row_for(&self, doc_id: &str) -> Option<&AuditRow> {
        self.audit
            .as_ref()
            .filter(|a| a.available)
            .and_then(|a| a.rows.iter().find(|r| r.code == doc_id))
    }

    pub fn status_counts_ext(&self) -> (usize, usize, usize, usize, usize) {
        let mut silver = 0;
        let mut failed = 0;
        let mut gold = 0;
        let mut disputed = 0;
        for d in &self.docs {
            match d.status.as_str() {
                "gold_verified" => gold += 1,
                "disputed" => disputed += 1,
                _ => silver += 1,
            }
            if self.audit_row_for(&d.doc_id).is_some_and(|r| !r.passed) {
                failed += 1;
            }
        }
        (self.docs.len(), silver, failed, gold, disputed)
    }

    pub fn format_group_counts(&self) -> (usize, usize, usize) {
        let mut pdf = 0;
        let mut office = 0;
        let mut other = 0;
        for d in &self.docs {
            let lower = d.format.to_ascii_lowercase();
            if lower == "pdf" {
                pdf += 1;
            } else if is_office_format(&lower) {
                office += 1;
            } else {
                other += 1;
            }
        }
        (pdf, office, other)
    }

    pub fn filtered_docs(&self) -> Vec<&ReviewListItem> {
        let q = self.search_query.trim().to_ascii_lowercase();
        self.docs
            .iter()
            .filter(|d| {
                let audit_failed = self.audit_row_for(&d.doc_id).is_some_and(|r| !r.passed);
                self.status_filter.matches_item(&d.status, audit_failed)
            })
            .filter(|d| self.format_group.matches(&d.format))
            .filter(|d| {
                if q.is_empty() {
                    return true;
                }
                d.doc_id.to_ascii_lowercase().contains(&q)
                    || d.title.to_ascii_lowercase().contains(&q)
                    || d.format.to_ascii_lowercase().contains(&q)
                    || d.family_id.to_ascii_lowercase().contains(&q)
                    || d.group.to_ascii_lowercase().contains(&q)
            })
            .collect()
    }

    pub fn active_doc_position(&self) -> Option<(usize, usize)> {
        let sel = self.selected_doc_id.as_deref()?;
        let filtered = self.filtered_docs();
        let idx = filtered.iter().position(|d| d.doc_id == sel)?;
        Some((idx + 1, filtered.len()))
    }
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use super::*;
    use crate::api::AuditSummary;
    use crate::state::AppState;

    fn item(id: &str, status: &str, fmt: &str, fam: &str) -> ReviewListItem {
        ReviewListItem {
            doc_id: id.into(),
            group: "common".into(),
            title: format!("Title {id}"),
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
        assert_eq!(st.review_screen, ReviewScreen::List);
        assert!(!st.has_reviewer());
        st.reviewer = "alice".into();
        assert!(st.has_reviewer());
        st.docs = vec![
            item("DOC-A", "silver", "pdf", "fam_1"),
            item("DOC-B", "gold_verified", "pdf", "fam_2"),
            item("DOC-C", "disputed", "xlsx", "fam_3"),
            item("DOC-D", "silver", "zip", "fam_4"),
        ];
        st.audit = Some(AuditSummary {
            schema: "control-audit/1".into(),
            available: true,
            total: 4,
            passed: 3,
            failed: 1,
            by_format: Default::default(),
            rows: vec![AuditRow {
                code: "DOC-A".into(),
                format: "pdf".into(),
                ref_status: "silver".into(),
                passed: false,
                matched: 1,
                missing_blocks: 2,
                extra_blocks: 1,
                critical_mismatches: 1,
                topology_diffs: 0,
                native_gaps: vec![],
                page_set_iou: Some(0.9),
                cdm: Some(0.5),
            }],
        });
        assert_eq!(st.status_counts(), (4, 2, 1, 1));
        assert_eq!(st.status_counts_ext(), (4, 2, 1, 1, 1));
        assert_eq!(st.pdf_counts(), (1, 2));
        assert_eq!(st.format_group_counts(), (2, 1, 1));
        st.status_filter = StatusFilter::Silver;
        assert_eq!(st.filtered_docs().len(), 2);
        st.status_filter = StatusFilter::FailedAudit;
        assert_eq!(st.filtered_docs()[0].doc_id, "DOC-A");
        assert_eq!(
            format_audit_reason_ru(&st.audit.as_ref().unwrap().rows[0]),
            "числа/поля: 1 · пропущено блоков: 2 · лишних блоков: 1"
        );
        st.status_filter = StatusFilter::All;
        st.format_group = FormatGroupFilter::Office;
        assert_eq!(st.filtered_docs()[0].doc_id, "DOC-C");
        st.format_group = FormatGroupFilter::Pdf;
        assert_eq!(st.filtered_docs().len(), 2);
        st.search_query = "Title DOC-B".into();
        assert_eq!(st.filtered_docs()[0].doc_id, "DOC-B");
    }
}
