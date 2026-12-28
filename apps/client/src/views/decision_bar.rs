//! Pinned bottom decision bar with plain Russian labels and unobtrusive reviewer prompt.

use cpui::{Color, Ui};

use crate::api::{ReviewDocument, StatusRequest};
use crate::state::{AppState, BackgroundWorker, format_audit_reason_ru, format_discrepancy_ru};

pub fn draw_decision_bar(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    worker: &BackgroundWorker,
    doc: &ReviewDocument,
    audit_failed: bool,
) {
    let disc_items = &doc.snapshot.provenance.discrepancies;
    let discs = disc_items.len();
    let approve_disabled = discs > 0 && !state.allow_with_discrepancies;
    let audit_reason = state
        .audit_row_for(&doc.doc_id)
        .filter(|r| !r.passed)
        .map(format_audit_reason_ru);

    ui.column()
        .w_fill()
        .p(12)
        .gap(8)
        .bg(Color::hex(0x12161F))
        .border(1, Color::hex(0x2F3B52))
        .rounded(6)
        .children(|ui| {
            if audit_failed {
                let reason_text = audit_reason.as_deref().unwrap_or("есть расхождения");
                ui.text(format_args!(
                    "Автопроверка нашла расхождения ({reason_text}) — сверьте проблемные места с оригиналом."
                ))
                .text_size(11)
                .text_color(Color::hex(0xFBBF24));
            }
            if discs > 0 {
                ui.column()
                    .w_fill()
                    .p(8)
                    .gap(3)
                    .rounded(4)
                    .bg(Color::hex(0x22171A))
                    .border(1, Color::hex(0x5B232D))
                    .children(|ui| {
                        ui.text(format_args!("Найденные расхождения ({discs}):"))
                            .text_size(11)
                            .font_semibold()
                            .text_color(Color::hex(0xFCA5A5));
                        for item in disc_items.iter().take(3) {
                            ui.text(format_args!("• {}", format_discrepancy_ru(item)))
                                .text_size(11)
                                .text_color(Color::hex(0xFECACA));
                        }
                        if discs > 3 {
                            ui.text(format_args!("… и ещё {}", discs - 3))
                                .text_size(10)
                                .muted();
                        }
                    });
                ui.row().w_fill().gap(6).items_center().children(|ui| {
                    ui.checkbox(
                        &mut state.allow_with_discrepancies,
                        format!("Подтвердить с учётом расхождений ({discs})"),
                    );
                });
            }

            ui.text_input(&mut state.review_notes)
                .w_fill()
                .small()
                .placeholder("Заметка к решению (необязательно)...");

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
                .py(9)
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
                    ui.text("Утвердить как эталон")
                        .text_size(13)
                        .font_bold()
                        .text_color(approve_fg);
                });
            if !approve_disabled && approve_resp.clicked() {
                let req = StatusRequest {
                    status: "gold_verified".into(),
                    reviewer: String::new(),
                    notes: non_empty(&state.review_notes),
                    allow_with_discrepancies: Some(state.allow_with_discrepancies),
                };
                state.request_status(doc.doc_id.clone(), req, worker);
            }

            ui.flow().w_fill().gap(6).items_center().children(|ui| {
                if ui.button("Есть ошибка — на разбор").small().danger().clicked() {
                    let req = StatusRequest {
                        status: "disputed".into(),
                        reviewer: String::new(),
                        notes: non_empty(&state.review_notes),
                        allow_with_discrepancies: None,
                    };
                    state.request_status(doc.doc_id.clone(), req, worker);
                }
                if ui.button("Снять решение").small().outline().clicked() {
                    let req = StatusRequest {
                        status: "silver".into(),
                        reviewer: String::new(),
                        notes: non_empty(&state.review_notes),
                        allow_with_discrepancies: None,
                    };
                    state.request_status(doc.doc_id.clone(), req, worker);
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
