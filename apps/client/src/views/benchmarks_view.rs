//! Control view for the declarative OCR × Agent benchmark matrix (Russian).

use cpui::{Color, Ui};

use crate::api::BenchmarkRunRequest;
use crate::state::{AppState, BackgroundWorker, WorkerCmd};
use crate::views::pill;

pub fn draw_benchmarks_view(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let actor_ok = state.has_reviewer();
    let actor = state.reviewer.trim().to_string();

    ui.scroll().fill().p(16).children(|ui| {
        ui.column().w_fill().gap(12).children(|ui| {
            ui.row().w_fill().items_center().gap(8).children(|ui| {
                ui.heading("Матрица бенчмарков (local_ocr × профиль агента)");
                ui.spacer();
                if ui.button("Обновить").small().outline().clicked() {
                    worker.send(WorkerCmd::LoadMatrix);
                }
                if ui
                    .button("Запустить Dry-Run")
                    .small()
                    .primary()
                    .disabled(!actor_ok)
                    .clicked()
                {
                    worker.send(WorkerCmd::RunMatrix {
                        req: BenchmarkRunRequest {
                            actor: actor.clone(),
                            dry_run: true,
                        },
                    });
                }
            });

            if let Some(err) = state.matrix_error.as_deref() {
                ui.card().w_fill().p(10).children(|ui| {
                    ui.text(format_args!("API матрицы недоступен: {err}"))
                        .text_color(Color::hex(0xFCA5A5));
                });
            }

            let Some(view) = state.matrix.clone() else {
                ui.text("Загрузка матрицы бенчмарков...").muted();
                return;
            };

            ui.card().w_fill().p(10).gap(4).children(|ui| {
                ui.flow().w_fill().items_center().gap(8).children(|ui| {
                    pill(
                        ui,
                        if view.formal_eval_ready {
                            "формальный прогон ГОТОВ"
                        } else {
                            "формальный прогон ЗАКРЫТ (0 gold_verified)"
                        },
                        if view.formal_eval_ready {
                            Color::hex(0x163829)
                        } else {
                            Color::hex(0x3F2F1D)
                        },
                        if view.formal_eval_ready {
                            Color::hex(0x52D18A)
                        } else {
                            Color::hex(0xFBBF24)
                        },
                    );
                    ui.text(format_args!(
                        "утверждённых эталонов gold: {} / {} | dry_run={}",
                        view.gold_approved_count, view.total_snapshots, view.dry_run
                    ))
                    .text_sm()
                    .muted();
                });
                if let Some(path) = view.report_path.as_deref() {
                    ui.text(format_args!("Отчёт: {path}")).text_size(11).muted();
                }
                if !actor_ok {
                    ui.text("Укажите имя ревьюера в верхней панели для запуска dry-run матрицы.")
                        .text_size(11)
                        .text_color(Color::hex(0xFBBF24));
                }
            });

            ui.column().w_fill().gap(6).children(|ui| {
                for combo in &view.combinations {
                    let (bg, fg, label) = if combo.eligible {
                        (Color::hex(0x163829), Color::hex(0x52D18A), "готов")
                    } else {
                        (
                            Color::hex(0x2B3040),
                            Color::hex(0xC5CEDE),
                            combo.failure_status.as_deref().unwrap_or("выключен"),
                        )
                    };
                    ui.card().w_fill().p(10).gap(4).children(|ui| {
                        ui.flow().w_fill().items_center().gap(8).children(|ui| {
                            ui.text(&combo.id).font_semibold();
                            pill(
                                ui,
                                &combo.local_ocr,
                                Color::hex(0x1E2532),
                                Color::hex(0x93C5FD),
                            );
                            ui.text("×").muted();
                            pill(
                                ui,
                                &combo.agent_profile,
                                Color::hex(0x2A233A),
                                Color::hex(0xC4B5FD),
                            );
                            ui.spacer();
                            pill(ui, label, bg, fg);
                        });
                        ui.text(format_args!(
                            "задача={} | драйвер={} | модель={} ({}) | effort={} | включён={}",
                            combo.task_id,
                            combo.driver,
                            combo.model,
                            combo.model_family,
                            combo.effort.as_deref().unwrap_or("-"),
                            if combo.enabled { "да" } else { "нет" },
                        ))
                        .text_size(11)
                        .muted();
                        if !combo.rejections.is_empty() {
                            let joined: Vec<String> =
                                combo.rejections.iter().map(|pair| pair.join(":")).collect();
                            ui.text(format_args!("причины блокировки: {}", joined.join(", ")))
                                .text_size(11)
                                .text_color(Color::hex(0xFBBF24));
                        }
                    });
                }
            });
        });
    });
}
