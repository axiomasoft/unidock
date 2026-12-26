//! Pinned bottom decision bar for explicit human approval (`gold_verified`), dispute, and next doc.

use cpui::{Color, Ui};

use crate::api::{ReviewDocument, StatusRequest};
use crate::state::{AppState, BackgroundWorker, WorkerCmd};

pub fn draw_decision_bar(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    worker: &BackgroundWorker,
    doc: &ReviewDocument,
    audit_failed: bool,
) {
    let discs = doc.snapshot.provenance.discrepancies.len();
    let reviewer_ok = state.has_reviewer();
    let approve_disabled = !reviewer_ok
        || (discs > 0
            && !(state.allow_with_discrepancies && !state.review_notes.trim().is_empty()));

    ui.column()
        .w_fill()
        .p(10)
        .gap(6)
        .bg(Color::hex(0x12161F))
        .border(1, Color::hex(0x2F3B52))
        .rounded(6)
        .children(|ui| {
            if !reviewer_ok {
                ui.text("Введите имя ревьюера в верхней панели, чтобы редактировать и утверждать эталоны.")
                    .text_size(11)
                    .text_color(Color::hex(0xFBBF24));
            } else if audit_failed {
                ui.text("В последнем аудите есть расхождения с локальным синтезом — сверьте с оригиналом.")
                    .text_size(11)
                    .text_color(Color::hex(0xFBBF24));
            }
            if discs > 0 {
                ui.row().w_fill().gap(6).items_center().children(|ui| {
                    ui.checkbox(
                        &mut state.allow_with_discrepancies,
                        format!("Разрешить утверждение с расхождениями ({discs}) — нужна заметка"),
                    );
                });
            }

            ui.text_input(&mut state.review_notes)
                .w_fill()
                .small()
                .placeholder("Комментарий / заметка к решению...");

            // Prominent green approval button
            let approve_bg = if approve_disabled {
                Color::hex(0x1E2F26)
            } else {
                Color::hex(0x16A34A)
            };
            let approve_fg = if approve_disabled {
                Color::hex(0x6B8A78)
            } else {
                Color::hex(0xFFFFFF)
            };
            let (_, approve_resp) = ui
                .row()
                .w_fill()
                .py(8)
                .px(12)
                .rounded(6)
                .bg(approve_bg)
                .border(
                    1,
                    if approve_disabled {
                        Color::hex(0x274032)
                    } else {
                        Color::hex(0x22C55E)
                    },
                )
                .center()
                .children_with_response(|ui| {
                    ui.text("Утвердить эталон (gold_verified)")
                        .text_size(13)
                        .font_bold()
                        .text_color(approve_fg);
                });
            if !approve_disabled && approve_resp.clicked() {
                worker.send(WorkerCmd::SetStatus {
                    doc_id: doc.doc_id.clone(),
                    req: StatusRequest {
                        status: "gold_verified".into(),
                        reviewer: state.reviewer.trim().into(),
                        notes: non_empty(&state.review_notes),
                        allow_with_discrepancies: Some(state.allow_with_discrepancies),
                    },
                });
            }

            ui.flow().w_fill().gap(6).items_center().children(|ui| {
                if ui
                    .button("Отметить спорным (disputed)")
                    .small()
                    .danger()
                    .disabled(!reviewer_ok)
                    .clicked()
                {
                    worker.send(WorkerCmd::SetStatus {
                        doc_id: doc.doc_id.clone(),
                        req: StatusRequest {
                            status: "disputed".into(),
                            reviewer: state.reviewer.trim().into(),
                            notes: non_empty(&state.review_notes),
                            allow_with_discrepancies: None,
                        },
                    });
                }
                if ui
                    .button("Вернуть в silver")
                    .small()
                    .outline()
                    .disabled(!reviewer_ok)
                    .clicked()
                {
                    worker.send(WorkerCmd::SetStatus {
                        doc_id: doc.doc_id.clone(),
                        req: StatusRequest {
                            status: "silver".into(),
                            reviewer: state.reviewer.trim().into(),
                            notes: non_empty(&state.review_notes),
                            allow_with_discrepancies: None,
                        },
                    });
                }
                ui.spacer();
                if ui
                    .button("Следующий непроверенный →")
                    .small()
                    .primary()
                    .clicked()
                {
                    state.select_next_unverified(worker);
                }
            });

            if let Some(notice) = state.last_saved_notice.as_deref() {
                ui.text(notice)
                    .text_size(11)
                    .text_color(Color::hex(0x86EFAC));
            }
        });
}

fn non_empty(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}
