//! Control view for `tools-config/2` agent profiles and fail-closed gates (Russian).

use cpui::{Color, Ui};

use crate::api::{ProfileUpdateRequest, SettingsUpdateRequest};
use crate::state::{AppState, BackgroundWorker, WorkerCmd};
use crate::views::pill;

pub fn draw_providers_view(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    let actor_ok = state.has_reviewer();
    let actor = state.reviewer.trim().to_string();

    ui.scroll().fill().p(16).children(|ui| {
        ui.column().w_fill().gap(12).children(|ui| {
            ui.row().w_fill().items_center().gap(8).children(|ui| {
                ui.heading("Провайдеры и защитные гейты (tools-config/2)");
                ui.spacer();
                if ui.button("Перезагрузить").small().outline().clicked() {
                    worker.send(WorkerCmd::LoadProviders);
                }
            });

            if let Some(err) = state.providers_error.as_deref() {
                ui.card().w_fill().p(10).children(|ui| {
                    ui.text(format_args!("Control API недоступен: {err}"))
                        .text_color(Color::hex(0xFCA5A5));
                    ui.text("Запустите сервер через ./ops/studio.sh или python3 -B -m adapters.host.review.")
                        .muted()
                        .text_sm();
                });
            }

            let Some(view) = state.providers.clone() else {
                ui.text("Загрузка конфигурации провайдеров...").muted();
                return;
            };

            ui.card().w_fill().p(12).gap(8).children(|ui| {
                ui.flow().w_fill().items_center().gap(8).children(|ui| {
                    ui.text(format_args!("Схема: {}", view.config_schema))
                        .font_semibold();
                    pill(
                        ui,
                        if view.is_runtime_override {
                            "runtime-переопределение"
                        } else {
                            "шаблон (только чтение)"
                        },
                        Color::hex(0x1E293B),
                        Color::hex(0x93C5FD),
                    );
                    ui.spacer();
                    ui.text(format_args!(
                        "каскад: {} | приоритетный: {}",
                        view.cascade_scheme, view.preferred_agent
                    ))
                    .text_sm()
                    .muted();
                });
                ui.text(format_args!("Источник: {}", view.source_path))
                    .text_size(11)
                    .muted();

                ui.flow().w_fill().gap(8).items_center().children(|ui| {
                    let grant_label = if view.agent_grant {
                        "Разрешение агентов: ВКЛ"
                    } else {
                        "Разрешение агентов: ВЫКЛ"
                    };
                    if ui
                        .button(grant_label)
                        .small()
                        .disabled(!actor_ok)
                        .when(view.agent_grant, |b| b.primary())
                        .when(!view.agent_grant, |b| b.outline())
                        .clicked()
                    {
                        worker.send(WorkerCmd::UpdateSettings {
                            req: SettingsUpdateRequest {
                                actor: actor.clone(),
                                agent_grant: Some(!view.agent_grant),
                                pdf_ocr_enabled: None,
                                physical_deletion_enabled: None,
                                cascade_scheme: None,
                                preferred_agent: None,
                            },
                        });
                    }
                    let ocr_label = if view.pdf_ocr_enabled {
                        "PDF OCR: ВКЛ"
                    } else {
                        "PDF OCR: ВЫКЛ"
                    };
                    if ui
                        .button(ocr_label)
                        .small()
                        .disabled(!actor_ok)
                        .when(view.pdf_ocr_enabled, |b| b.primary())
                        .when(!view.pdf_ocr_enabled, |b| b.outline())
                        .clicked()
                    {
                        worker.send(WorkerCmd::UpdateSettings {
                            req: SettingsUpdateRequest {
                                actor: actor.clone(),
                                agent_grant: None,
                                pdf_ocr_enabled: Some(!view.pdf_ocr_enabled),
                                physical_deletion_enabled: None,
                                cascade_scheme: None,
                                preferred_agent: None,
                            },
                        });
                    }
                    pill(
                        ui,
                        if view.physical_deletion_enabled {
                            "физ. удаление: ВКЛ"
                        } else {
                            "физ. удаление: ЗАБЛОКИРОВАНО (keep)"
                        },
                        Color::hex(0x3B1D24),
                        Color::hex(0xFCA5A5),
                    );
                });
                if !actor_ok {
                    ui.text("Введите имя ревьюера в верхней панели, чтобы менять профили и флаги.")
                        .text_size(11)
                        .text_color(Color::hex(0xFBBF24));
                }
            });

            ui.column().w_fill().gap(6).children(|ui| {
                for prof in &view.profiles {
                    ui.card().w_fill().p(10).gap(4).children(|ui| {
                        ui.flow().w_fill().items_center().gap(8).children(|ui| {
                            ui.text(&prof.profile_id).font_semibold();
                            pill(ui, &prof.driver, Color::hex(0x252A36), Color::hex(0xE2E8F0));
                            pill(
                                ui,
                                &prof.model_family,
                                Color::hex(0x1E2532),
                                Color::hex(0x93C5FD),
                            );
                            pill(
                                ui,
                                &prof.privacy_tier,
                                Color::hex(0x1E2B26),
                                Color::hex(0x6EE7B7),
                            );
                            pill(
                                ui,
                                &prof.cost_tier,
                                Color::hex(0x2E261A),
                                Color::hex(0xFBBF24),
                            );
                            if prof.available {
                                pill(ui, "бинарник OK", Color::hex(0x163829), Color::hex(0x52D18A));
                            } else {
                                pill(
                                    ui,
                                    prof.unavailable_reason.as_deref().unwrap_or("недоступен"),
                                    Color::hex(0x471E24),
                                    Color::hex(0xF87171),
                                );
                            }
                            if prof.hard_disabled {
                                pill(
                                    ui,
                                    "жёстко выключен",
                                    Color::hex(0x471E24),
                                    Color::hex(0xF87171),
                                );
                            }
                            ui.spacer();
                            let toggle_label = if prof.enabled { "Выключить" } else { "Включить" };
                            let mut btn = ui
                                .button(toggle_label)
                                .small()
                                .disabled(!actor_ok || prof.hard_disabled);
                            btn = if prof.enabled {
                                btn.danger()
                            } else {
                                btn.primary()
                            };
                            if btn.clicked() {
                                worker.send(WorkerCmd::UpdateProfile {
                                    profile_id: prof.profile_id.clone(),
                                    req: ProfileUpdateRequest {
                                        actor: actor.clone(),
                                        enabled: Some(!prof.enabled),
                                        model: None,
                                        effort: None,
                                    },
                                });
                            }
                        });
                        ui.text(format_args!(
                            "модель={} | effort={} | приоритет={} | возможности={}",
                            prof.model,
                            prof.effort.as_deref().unwrap_or("-"),
                            prof.priority,
                            prof.capabilities.join(", "),
                        ))
                        .text_size(11)
                        .muted()
                        .text_color(t.muted_foreground);
                    });
                }
            });
        });
    });
}
