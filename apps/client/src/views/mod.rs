//! Modular Russian UI views for the unidock desktop Review Studio.

pub mod audit_view;
pub mod benchmarks_view;
pub mod decision_bar;
pub mod doc_list;
pub mod hotkeys;
pub mod inspector;
pub mod page_canvas;
pub mod providers_view;
pub mod table_grid;
pub mod training_view;

use cpui::{Color, Ui};

use crate::state::{AppState, BackgroundWorker, NavTab, WorkerCmd};

pub fn pill(ui: &mut Ui<'_>, label: &str, bg: Color, fg: Color) {
    ui.row()
        .px(6)
        .py(2)
        .rounded(4)
        .bg(bg)
        .items_center()
        .children(|ui| {
            ui.text(label).text_size(11).text_color(fg).font_semibold();
        });
}

pub fn status_colors(status: &str) -> (Color, Color) {
    match status {
        "gold_verified" => (Color::hex(0x163829), Color::hex(0x52D18A)),
        "disputed" => (Color::hex(0x471E24), Color::hex(0xF87171)),
        _ => (Color::hex(0x2B3040), Color::hex(0xC5CEDE)),
    }
}

pub fn status_label_ru(status: &str) -> &'static str {
    match status {
        "gold_verified" => "GOLD",
        "disputed" => "СПОРНЫЙ",
        _ => "SILVER",
    }
}

pub fn role_label_ru(role: &str) -> &'static str {
    match role {
        "title" => "Заголовок",
        "header" => "Шапка",
        "paragraph" => "Абзац",
        "table" => "Таблица",
        "stamp" => "Печать",
        "signature" => "Подпись",
        "footnote" => "Сноска",
        "sidebar" => "Боковой блок",
        "drawing_callout" => "Выноска",
        "unreadable" => "Нечитаемо / пропуск",
        _ => "Блок",
    }
}

pub fn value_state_colors(state: &str) -> (Color, Color) {
    match state {
        "zero" => (Color::hex(0x1F364A), Color::hex(0x60A5FA)),
        "empty" => (Color::hex(0x36363A), Color::hex(0xD4D4D8)),
        "absent" => (Color::hex(0x3F2F1D), Color::hex(0xFBBF24)),
        "gap" => (Color::hex(0x4A1D24), Color::hex(0xFB7185)),
        "present" => (Color::hex(0x1D3326), Color::hex(0x6EE7B7)),
        _ => (Color::hex(0x2A2F3A), Color::hex(0x94A3B8)),
    }
}

pub fn value_state_label_ru(state: &str) -> &'static str {
    match state {
        "zero" => "0 (ноль)",
        "empty" => "\"\" (пусто)",
        "absent" => "absent (прочерк)",
        "gap" => "gap (пропуск)",
        "present" => "present",
        _ => "—",
    }
}

pub fn draw_top_bar(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    let total_docs = state.docs.len();
    let approved_docs = state.approved_count;
    let (pdf_gold, pdf_total) = state.pdf_counts();
    let gold_frac = if total_docs == 0 {
        0.0
    } else {
        approved_docs as f64 / total_docs as f64
    };
    let reviewer_missing = !state.has_reviewer();

    ui.column()
        .w_fill()
        .bg(t.surface)
        .border(1, t.border)
        .children(|ui| {
            // Row 1: Navigation tabs + Reviewer input + Refresh
            ui.row()
                .w_fill()
                .px(12)
                .py(7)
                .gap(6)
                .items_center()
                .children(|ui| {
                    ui.heading("unidock").text_size(15);
                    ui.vertical_separator();

                    for (tab, label) in [
                        (NavTab::Review, "Сверка эталонов"),
                        (NavTab::Providers, "Провайдеры"),
                        (NavTab::Benchmarks, "Бенчмарки"),
                        (NavTab::Audit, "Аудит корпуса"),
                        (NavTab::Training, "Обучение"),
                    ] {
                        let mut btn = ui.button(label).small();
                        btn = if state.tab == tab {
                            btn.primary()
                        } else {
                            btn.ghost()
                        };
                        if btn.clicked() {
                            state.tab = tab;
                            match tab {
                                NavTab::Review => worker.send(WorkerCmd::LoadList),
                                NavTab::Providers => worker.send(WorkerCmd::LoadProviders),
                                NavTab::Benchmarks => worker.send(WorkerCmd::LoadMatrix),
                                NavTab::Audit => worker.send(WorkerCmd::LoadAudit),
                                NavTab::Training => worker.send(WorkerCmd::LoadTraining),
                            }
                        }
                    }

                    ui.spacer();
                    let label_color = if reviewer_missing {
                        Color::hex(0xFBBF24)
                    } else {
                        t.muted_foreground
                    };
                    ui.text("Ревьюер:")
                        .text_sm()
                        .text_color(label_color)
                        .font_semibold();
                    ui.row()
                        .rounded(5)
                        .border(
                            1,
                            if reviewer_missing {
                                Color::hex(0xD97706)
                            } else {
                                Color::hex(0x334155)
                            },
                        )
                        .children(|ui| {
                            ui.text_input(&mut state.reviewer)
                                .w(165)
                                .small()
                                .placeholder("имя для утверждения");
                        });
                    if ui.button("Обновить").small().outline().clicked() {
                        worker.send(WorkerCmd::LoadList);
                        worker.send(WorkerCmd::LoadAudit);
                        worker.send(WorkerCmd::LoadProviders);
                        worker.send(WorkerCmd::LoadMatrix);
                        worker.send(WorkerCmd::LoadTraining);
                    }
                });

            // Row 2: Progress bar + Endpoint + Hotkey hint
            ui.row()
                .w_fill()
                .px(12)
                .py(5)
                .gap(10)
                .items_center()
                .bg(Color::hex(0x13161D))
                .children(|ui| {
                    ui.text(format_args!(
                        "Эталоны gold: {approved_docs} / {total_docs} (PDF: {pdf_gold} / {pdf_total})"
                    ))
                    .text_size(12)
                    .font_semibold()
                    .text_color(Color::hex(0x86EFAC));
                    ui.progress(gold_frac).w(140);
                    pill(
                        ui,
                        &state.endpoint_label,
                        Color::hex(0x1E2532),
                        Color::hex(0x93C5FD),
                    );
                    ui.spacer();
                    ui.text("Alt+↑/↓ док · PgUp/PgDn стр · Ctrl+±/0 масштаб · B рамки")
                        .text_size(11)
                        .muted();
                });
        });

    if let Some(err) = state.banner_error.clone() {
        ui.row()
            .w_fill()
            .px(12)
            .py(6)
            .bg(Color::hex(0x3B1820))
            .items_center()
            .gap(8)
            .children(|ui| {
                ui.text(err).text_sm().text_color(Color::hex(0xFCA5A5));
                ui.spacer();
                if ui.button("Закрыть").small().ghost().clicked() {
                    state.banner_error = None;
                }
            });
    } else if let Some(info) = state.banner_info.clone() {
        ui.row()
            .w_fill()
            .px(12)
            .py(6)
            .bg(Color::hex(0x163125))
            .items_center()
            .gap(8)
            .children(|ui| {
                ui.text(info).text_sm().text_color(Color::hex(0x86EFAC));
                ui.spacer();
                if ui.button("Закрыть").small().ghost().clicked() {
                    state.banner_info = None;
                }
            });
    }
}
