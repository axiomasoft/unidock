//! Corpus synthesis audit summary view (Russian) with jump-to-Review action.

use cpui::Ui;

use crate::state::{AppState, BackgroundWorker, NavTab, WorkerCmd};
use crate::views::palette::studio_palette;
use crate::views::pill;

pub fn draw_audit_view(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let p = studio_palette(ui.theme());
    ui.scroll().fill().p(16).children(|ui| {
        ui.column().w_fill().gap(12).children(|ui| {
            ui.row().w_fill().items_center().gap(8).children(|ui| {
                ui.heading("Аудит синтеза корпуса");
                ui.checkbox(&mut state.audit_failed_only, "Только FAIL");
                ui.spacer();
                if ui.button("Обновить").small().outline().clicked() {
                    worker.send(WorkerCmd::LoadAudit);
                }
            });

            if let Some(err) = state.audit_error.as_deref() {
                ui.card().w_fill().p(10).children(|ui| {
                    ui.text(format_args!("API аудита недоступен: {err}"))
                        .text_color(p.err_fg);
                });
            }

            let Some(summary) = state.audit.clone() else {
                ui.text("Загрузка отчёта аудита...").muted();
                return;
            };
            if !summary.available {
                ui.card().w_fill().p(10).children(|ui| {
                    ui.text("Файл target/reports/corpus-synthesis-audit.json ещё не сформирован.")
                        .muted();
                });
                return;
            }

            ui.row().w_fill().gap(8).children(|ui| {
                pill(
                    ui,
                    &format!("PASS: {}/{}", summary.passed, summary.total),
                    p.ok_bg,
                    p.ok_fg,
                );
                pill(ui, &format!("FAIL: {}", summary.failed), p.err_bg, p.err_fg);
            });

            ui.card().w_fill().p(10).gap(4).children(|ui| {
                ui.text("По форматам").font_semibold();
                ui.flow().w_fill().gap(6).children(|ui| {
                    for (fmt, st) in &summary.by_format {
                        let (bg, fg) = if st.failed == 0 {
                            (p.ok_bg, p.ok_fg)
                        } else {
                            (p.err_bg, p.err_fg)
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
                        (p.ok_bg, p.ok_fg, "OK")
                    } else {
                        (p.err_bg, p.err_fg, "Ошибка")
                    };
                    let teds = if row.topology_diffs == 0 {
                        1.0
                    } else {
                        (1.0 - 0.25 * row.topology_diffs as f64).max(0.0)
                    };
                    ui.card().w_fill().p(8).gap(2).children(|ui| {
                        ui.flow().w_fill().items_center().gap(8).children(|ui| {
                            ui.text(&row.code).font_semibold().text_size(12);
                            pill(ui, &row.format.to_uppercase(), p.neutral_bg, p.neutral_fg);
                            pill(ui, lbl, bg, fg);
                            ui.text(format_args!(
                                "matched={} missing={} extra={} crit={} topo={} IoU={} TEDS={teds:.2} CDM={}",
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
                            if ui.button("Открыть").small().outline().clicked() {
                                inspect_code = Some(row.code.clone());
                            }
                        });
                        if !row.native_gaps.is_empty() {
                            ui.text(format_args!("gaps: {}", row.native_gaps.join(", ")))
                                .text_size(10)
                                .text_color(p.err_fg);
                        }
                    });
                }
            });

            if let Some(code) = inspect_code {
                state.tab = NavTab::Review;
                state.open_doc(code, worker);
            }
        });
    });
}
