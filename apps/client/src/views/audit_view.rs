//! Corpus synthesis audit summary view with jump-to-Review action.

use cpui::{Color, Ui};

use crate::state::{AppState, BackgroundWorker, NavTab, WorkerCmd};
use crate::views::pill;

pub fn draw_audit_view(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    ui.scroll().fill().p(16).children(|ui| {
        ui.column().w_fill().gap(12).children(|ui| {
            ui.row().w_fill().items_center().gap(8).children(|ui| {
                ui.heading("Corpus Synthesis Audit");
                ui.checkbox(&mut state.audit_failed_only, "Failed only");
                ui.spacer();
                if ui.button("Refresh").small().outline().clicked() {
                    worker.send(WorkerCmd::LoadAudit);
                }
            });

            if let Some(err) = state.audit_error.as_deref() {
                ui.card().w_fill().p(10).children(|ui| {
                    ui.text(format_args!("Audit API unavailable: {err}"))
                        .text_color(Color::hex(0xFCA5A5));
                });
            }

            let Some(summary) = state.audit.clone() else {
                ui.text("Loading audit report...").muted();
                return;
            };
            if !summary.available {
                ui.card().w_fill().p(10).children(|ui| {
                    ui.text("No corpus-synthesis-audit.json found yet.").muted();
                });
                return;
            }

            ui.row().w_fill().gap(8).children(|ui| {
                pill(
                    ui,
                    &format!("PASS: {}/{}", summary.passed, summary.total),
                    Color::hex(0x163829),
                    Color::hex(0x52D18A),
                );
                pill(
                    ui,
                    &format!("FAIL: {}", summary.failed),
                    Color::hex(0x471E24),
                    Color::hex(0xF87171),
                );
            });

            // By-format breakdown
            ui.card().w_fill().p(10).gap(4).children(|ui| {
                ui.text("By Format").font_semibold();
                ui.flow().w_fill().gap(6).children(|ui| {
                    for (fmt, st) in &summary.by_format {
                        let (bg, fg) = if st.failed == 0 {
                            (Color::hex(0x163829), Color::hex(0x52D18A))
                        } else {
                            (Color::hex(0x471E24), Color::hex(0xFCA5A5))
                        };
                        pill(ui, &format!("{fmt}: {}/{}", st.passed, st.total), bg, fg);
                    }
                });
            });

            let mut inspect_code: Option<String> = None;
            ui.column().w_fill().gap(4).children(|ui| {
                for row in &summary.rows {
                    if state.audit_failed_only && row.passed {
                        continue;
                    }
                    let (bg, fg, lbl) = if row.passed {
                        (Color::hex(0x163829), Color::hex(0x52D18A), "PASS")
                    } else {
                        (Color::hex(0x471E24), Color::hex(0xF87171), "FAIL")
                    };
                    ui.card().w_fill().p(8).gap(2).children(|ui| {
                        ui.row().w_fill().items_center().gap(8).children(|ui| {
                            ui.text(&row.code).font_semibold().text_size(12);
                            pill(
                                ui,
                                &row.format.to_uppercase(),
                                Color::hex(0x252A36),
                                Color::hex(0xE2E8F0),
                            );
                            pill(ui, lbl, bg, fg);
                            ui.text(format_args!(
                                "matched={} missing={} extra={} crit={} topo={} iou={} cdm={}",
                                row.matched,
                                row.missing_blocks,
                                row.extra_blocks,
                                row.critical_mismatches,
                                row.topology_diffs,
                                row.page_set_iou
                                    .map(|v| format!("{v:.3}"))
                                    .unwrap_or_else(|| "-".into()),
                                row.cdm
                                    .map(|v| format!("{v:.3}"))
                                    .unwrap_or_else(|| "-".into()),
                            ))
                            .text_size(11)
                            .muted();
                            ui.spacer();
                            if ui.button("Inspect").small().outline().clicked() {
                                inspect_code = Some(row.code.clone());
                            }
                        });
                        if !row.native_gaps.is_empty() {
                            ui.text(format_args!("gaps: {}", row.native_gaps.join(", ")))
                                .text_size(10)
                                .text_color(Color::hex(0xFB7185));
                        }
                    });
                }
            });

            if let Some(code) = inspect_code {
                state.tab = NavTab::Review;
                state.selected_doc_id = Some(code.clone());
                state.page_no = 1;
                state.doc_loading = true;
                state.page_bitmap = None;
                worker.send(WorkerCmd::LoadDoc { doc_id: code });
            }
        });
    });
}
