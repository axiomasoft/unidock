//! Master-Detail screen modes, status/format filters, reviewer queue, and Russian audit text.

use std::collections::BTreeMap;

use serde_json::Value;

use crate::api::{AmendmentRequest, AuditRow, ReviewListItem, StatusRequest};
use crate::state::AppState;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ToastKind {
    Success,
    Error,
}

#[derive(Debug, Clone)]
pub struct PendingToast {
    pub kind: ToastKind,
    pub message: String,
}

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

pub fn is_spreadsheet_format(fmt: &str) -> bool {
    matches!(
        fmt.trim().to_ascii_lowercase().as_str(),
        "xlsx" | "xlsm" | "xlsb" | "xls" | "ods" | "csv"
    )
}

pub fn format_discrepancy_ru(val: &Value) -> String {
    let disc_type = val.get("type").and_then(Value::as_str).unwrap_or("");
    let reason = val.get("reason").and_then(Value::as_str).unwrap_or("");
    let loc = val
        .get("part")
        .or_else(|| val.get("origin"))
        .and_then(Value::as_str)
        .unwrap_or("");

    let desc = match reason {
        "unsupported_layer" => "неподдерживаемый вложенный файл или бинарный слой",
        "biff_drawing_or_note" => "в листе есть рисунки, заметки или графика (BIFF)",
        "biff_formula_projection" => "проекция формул старого формата Excel (BIFF)",
        "biff_display" => "не удалось вычислить отображаемый формат числа (BIFF)",
        "biff_missing_value" => "отсутствует сохранённое значение ячейки (BIFF)",
        "crc_mismatch" => "ошибка контрольной суммы (CRC) файла в архиве",
        "duplicate" => "дублирующееся имя файла внутри архива",
        "missing_directory" => "отсутствует каталог или заголовок архива",
        "unsupported" => "формат файла не поддерживается для автоматического разбора",
        "embedded_layer" => "непрочитанный встроенный объект",
        "binary_layer" => "непрочитанный бинарный блок",
        "invalid_layer" => "повреждённый дополнительный слой документа",
        "limit" => "превышен лимит размера или количества элементов",
        "" => match disc_type {
            "decimal_mismatch" => "ошибка арифметической проверки чисел",
            "zip_entry_anomaly" => "аномалия файла внутри архива",
            "archive_state" => "ошибка структуры архива",
            "probe_not_supported" => "формат не поддерживается",
            other if !other.is_empty() => other,
            _ => "неустановленное расхождение",
        },
        other => other,
    };

    if loc.is_empty() {
        desc.to_string()
    } else {
        format!("{loc}: {desc}")
    }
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

    pub fn unique_format_counts(&self) -> Vec<(String, usize)> {
        let mut counts: BTreeMap<String, usize> = BTreeMap::new();
        for d in &self.docs {
            let ext = d.format.trim().to_ascii_lowercase();
            if !ext.is_empty() {
                *counts.entry(ext).or_insert(0) += 1;
            }
        }
        counts.into_iter().collect()
    }

    pub fn has_active_filters(&self) -> bool {
        self.status_filter != StatusFilter::All
            || !self.format_filter.is_empty()
            || !self.search_query.trim().is_empty()
    }

    pub fn filtered_docs(&self) -> Vec<&ReviewListItem> {
        let q = self.search_query.trim().to_ascii_lowercase();
        let fmt_filter = self.format_filter.trim().to_ascii_lowercase();
        self.docs
            .iter()
            .filter(|d| {
                let audit_failed = self.audit_row_for(&d.doc_id).is_some_and(|r| !r.passed);
                self.status_filter.matches_item(&d.status, audit_failed)
            })
            .filter(|d| fmt_filter.is_empty() || d.format.trim().to_ascii_lowercase() == fmt_filter)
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

    use serde_json::json;

    use super::*;
    use crate::api::AuditSummary;
    use crate::state::AppState;

    fn item(id: &str, status: &str, fmt: &str, fam: &str) -> ReviewListItem {
        ReviewListItem {
            doc_id: id.into(),
            group: "common".into(),
            title: format!("Title {id}"),
            original_path: Some(format!("/tmp/{id}.{fmt}")),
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
    fn computes_status_unique_format_counts_and_filters() {
        let mut st = AppState::new(
            "http://127.0.0.1:8765".into(),
            "".into(),
            PathBuf::from("tmp"),
            crate::settings::StudioSettings::default(),
            None,
        );
        assert_eq!(st.review_screen, ReviewScreen::List);
        assert!(!st.has_active_filters());
        assert!(!st.has_reviewer());
        st.reviewer = "alice".into();
        assert!(st.has_reviewer());
        st.docs = vec![
            item("DOC-A", "silver", "pdf", "fam_1"),
            item("DOC-B", "gold_verified", "pdf", "fam_2"),
            item("DOC-C", "disputed", "xlsx", "fam_3"),
            item("DOC-D", "silver", "zip", "fam_4"),
            item("DOC-E", "silver", "gsfx", "fam_5"),
        ];
        st.audit = Some(AuditSummary {
            schema: "control-audit/1".into(),
            available: true,
            total: 5,
            passed: 4,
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
        assert_eq!(st.status_counts(), (5, 3, 1, 1));
        assert_eq!(st.status_counts_ext(), (5, 3, 1, 1, 1));
        assert_eq!(st.pdf_counts(), (1, 2));
        assert_eq!(
            st.unique_format_counts(),
            vec![
                ("gsfx".into(), 1),
                ("pdf".into(), 2),
                ("xlsx".into(), 1),
                ("zip".into(), 1),
            ]
        );
        st.status_filter = StatusFilter::Silver;
        assert_eq!(st.filtered_docs().len(), 3);
        st.status_filter = StatusFilter::FailedAudit;
        assert_eq!(st.filtered_docs()[0].doc_id, "DOC-A");
        assert_eq!(
            format_audit_reason_ru(&st.audit.as_ref().unwrap().rows[0]),
            "числа/поля: 1 · пропущено блоков: 2 · лишних блоков: 1"
        );
        st.status_filter = StatusFilter::All;
        st.format_filter = "gsfx".into();
        assert!(st.has_active_filters());
        assert_eq!(st.filtered_docs()[0].doc_id, "DOC-E");
        st.format_filter = "pdf".into();
        assert_eq!(st.filtered_docs().len(), 2);
        st.search_query = "Title DOC-B".into();
        assert_eq!(st.filtered_docs()[0].doc_id, "DOC-B");
    }

    #[test]
    fn formats_discrepancies_in_plain_russian() {
        let s1 = format_discrepancy_ru(
            &json!({"type": "reader_gap", "part": "sheet1", "reason": "biff_drawing_or_note"}),
        );
        assert!(s1.contains("sheet1") && s1.contains("рисунки"));
        let s2 = format_discrepancy_ru(
            &json!({"type": "zip_entry_anomaly", "origin": "0/0", "reason": "crc_mismatch"}),
        );
        assert!(s2.contains("0/0") && s2.contains("CRC"));
        let s3 = format_discrepancy_ru(&json!({"type": "decimal_mismatch"}));
        assert!(s3.contains("арифметической"));
    }
}
