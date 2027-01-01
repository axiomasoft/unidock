//! Pinned bottom decision bar with plain Russian labels and unobtrusive reviewer prompt.

use cpui::Ui;

use crate::api::{ReviewDocument, StatusRequest};
use crate::state::{AppState, BackgroundWorker, format_audit_reason_ru, format_discrepancy_ru};
use crate::views::palette::studio_palette;

pub fn draw_decision_bar(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    worker: &BackgroundWorker,
    doc: &ReviewDocument,
    audit_failed: bool,
) {
    let p = studio_palette(ui.theme());
    let disc_items = &doc.snapshot.provenance.discrepancies;
    let discs = disc_items.len();
    let dirty = state.has_unsaved_edits();
    let approve_disabled = dirty || (discs > 0 && !state.allow_with_discrepancies);
    let audit_reason = state
        .audit_row_for(&doc.doc_id)
        .filter(|r| !r.passed)
        .map(format_audit_reason_ru);

    ui.column()
        .w_fill()
        .p(12)
        .gap(8)
        .bg(p.panel_bg)
        .border(1, p.panel_border)
        .rounded(6)
        .children(|ui| {
            if audit_failed {
                let reason_text = audit_reason.as_deref().unwrap_or("есть расхождения");
                ui.text(format_args!(
                    "Автопроверка нашла расхождения ({reason_text}) — сверьте проблемные места с оригиналом."
                ))
                .text_size(11)
                .text_color(p.warn_fg);
            }
            if discs > 0 {
                ui.column()
                    .w_fill()
                    .p(8)
                    .gap(3)
                    .rounded(4)
                    .bg(p.disc_box_bg)
                    .border(1, p.disc_box_border)
                    .children(|ui| {
                        ui.text(format_args!("Найденные расхождения ({discs}):"))
                            .text_size(11)
                            .font_semibold()
                            .text_color(p.err_fg);
                        for item in disc_items.iter().take(3) {
                            ui.text(format_args!("• {}", format_discrepancy_ru(item)))
                                .text_size(11)
                                .text_color(p.err_soft_fg);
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

            if dirty {
                ui.text("Сохраните правки и сверьте документ заново.").text_size(11).text_color(p.warn_fg);
            }
            // Prominent green approval button
            let approve_bg = if approve_disabled {
                p.approve_dis_bg
            } else {
                p.approve_bg
            };
            let approve_fg = if approve_disabled {
                p.approve_dis_fg
            } else {
                p.approve_fg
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
                        p.approve_dis_border
                    } else {
                        p.approve_border
                    },
                )
                .center()
                .children_with_response(|ui| {
                    ui.text("Лично сверил этот файл")
                        .text_size(13)
                        .font_bold()
                        .text_color(approve_fg);
                });
            if !approve_disabled && approve_resp.clicked() {
                let req = StatusRequest {
                    revision: doc.revision.clone(),
                    status: "gold_verified".into(),
                    review_scope: Some("individual".into()),
                    reviewer: String::new(),
                    notes: non_empty(&state.review_notes),
                    allow_with_discrepancies: Some(state.allow_with_discrepancies),
                };
                state.request_status(doc.doc_id.clone(), req, worker);
            }

            ui.flow().w_fill().gap(6).items_center().children(|ui| {
                if ui.button("Есть ошибка — на разбор").small().danger().clicked() {
                    let req = StatusRequest {
                    revision: doc.revision.clone(),
                        status: "disputed".into(),
                        review_scope: None,
                        reviewer: String::new(),
                        notes: non_empty(&state.review_notes),
                        allow_with_discrepancies: None,
                    };
                    state.request_status(doc.doc_id.clone(), req, worker);
                }
                if ui.button("Снять решение").small().outline().clicked() {
                    let req = StatusRequest {
                    revision: doc.revision.clone(),
                        status: "silver".into(),
                        review_scope: None,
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
