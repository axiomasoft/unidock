//! Model training & Readiness Gate status screen (strictly gated on human-approved gold_verified).

use cpui::{Color, Ui};

use crate::state::{AppState, BackgroundWorker, WorkerCmd};
use crate::views::pill;

pub fn draw_training_view(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    ui.scroll().fill().p(16).children(|ui| {
        ui.column().w_fill().gap(12).children(|ui| {
            ui.row().w_fill().items_center().gap(8).children(|ui| {
                ui.heading("Model Training & Readiness Gates");
                ui.spacer();
                if ui.button("Refresh").small().outline().clicked() {
                    worker.send(WorkerCmd::LoadTraining);
                }
            });

            if let Some(err) = state.training_error.as_deref() {
                ui.card().w_fill().p(10).children(|ui| {
                    ui.text(format_args!("Training API unavailable: {err}"))
                        .text_color(Color::hex(0xFCA5A5));
                });
            }

            let Some(view) = state.training.clone() else {
                ui.text("Loading training status...").muted();
                return;
            };

            ui.card().w_fill().p(12).gap(6).children(|ui| {
                ui.flow().w_fill().gap(6).children(|ui| {
                    pill(
                        ui,
                        &format!("fallback: {}", view.fixed_fallback_ocr),
                        Color::hex(0x1E2532),
                        Color::hex(0x93C5FD),
                    );
                    pill(
                        ui,
                        &format!("gold_verified: {}", view.gold_verified),
                        Color::hex(0x163829),
                        Color::hex(0x52D18A),
                    );
                    pill(
                        ui,
                        &format!("silver: {}", view.silver),
                        Color::hex(0x2B3040),
                        Color::hex(0xC5CEDE),
                    );
                    pill(
                        ui,
                        &format!("disputed: {}", view.disputed),
                        Color::hex(0x471E24),
                        Color::hex(0xF87171),
                    );
                    pill(
                        ui,
                        if view.cohort_isolation_ok {
                            "D15 cohort isolation: OK"
                        } else {
                            "D15 cohort isolation: VIOLATION"
                        },
                        if view.cohort_isolation_ok {
                            Color::hex(0x163829)
                        } else {
                            Color::hex(0x471E24)
                        },
                        if view.cohort_isolation_ok {
                            Color::hex(0x52D18A)
                        } else {
                            Color::hex(0xF87171)
                        },
                    );
                });
                ui.text(format_args!(
                    "unique_families={} | validation_cohort={} | training_eligible_gold={} | catalog_epoch={} | registered_models={}",
                    view.unique_families,
                    view.validation_cohort_count,
                    view.training_eligible_gold,
                    view.catalog_epoch,
                    view.registered_models,
                ))
                .text_size(12)
                .muted();
                ui.text("Note: corpus/ snapshots are reserved strictly as cohort='validation' and must never enter training.")
                    .text_size(11)
                    .muted();
            });

            ui.column().w_fill().gap(8).children(|ui| {
                for br in &view.branches {
                    let (bg, fg, status_lbl) = if br.ready {
                        (Color::hex(0x163829), Color::hex(0x52D18A), "READY")
                    } else {
                        (Color::hex(0x3F2F1D), Color::hex(0xFBBF24), "BLOCKED")
                    };
                    ui.card().w_fill().p(12).gap(4).children(|ui| {
                        ui.row().w_fill().items_center().gap(8).children(|ui| {
                            ui.text(&br.model_name).font_semibold();
                            pill(ui, &br.contour, Color::hex(0x252A36), Color::hex(0xCBD5E1));
                            pill(ui, &br.branch, Color::hex(0x1E2532), Color::hex(0x93C5FD));
                            ui.spacer();
                            pill(ui, status_lbl, bg, fg);
                        });
                        ui.text(format_args!(
                            "real rows: {} / {} | families: {} / {} | min synthetic: {}",
                            br.current_real_rows,
                            br.min_real_rows,
                            br.current_families,
                            br.min_families,
                            br.min_synthetic_rows,
                        ))
                        .text_size(12)
                        .muted();
                        if !br.reasons.is_empty() {
                            ui.text(format_args!("gate reasons: {}", br.reasons.join("; ")))
                                .text_size(11)
                                .text_color(Color::hex(0xFBBF24));
                        }
                    });
                }
            });
        });
    });
}
