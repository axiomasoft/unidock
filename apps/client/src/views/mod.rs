//! Modular views for the unidock desktop client.

pub mod audit_view;
pub mod benchmarks_view;
pub mod doc_list;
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

pub fn draw_top_bar(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    ui.row()
        .w_fill()
        .px(12)
        .py(8)
        .gap(8)
        .items_center()
        .bg(t.surface)
        .border(1, t.border)
        .children(|ui| {
            ui.heading("unidock").text_size(15);
            pill(
                ui,
                &state.endpoint_label,
                Color::hex(0x1E2532),
                Color::hex(0x93C5FD),
            );
            ui.vertical_separator();

            for (tab, label) in [
                (NavTab::Review, "Review"),
                (NavTab::Providers, "Providers"),
                (NavTab::Benchmarks, "Benchmarks"),
                (NavTab::Audit, "Audit"),
                (NavTab::Training, "Training"),
            ] {
                let mut btn = ui.button(label).small();
                if state.tab == tab {
                    btn = btn.primary();
                } else {
                    btn = btn.ghost();
                }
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
            ui.text("Reviewer:").muted().text_sm();
            ui.text_input(&mut state.reviewer)
                .w(150)
                .small()
                .placeholder("required to approve");
            if ui.button("Refresh").small().outline().clicked() {
                worker.send(WorkerCmd::LoadList);
                worker.send(WorkerCmd::LoadAudit);
                worker.send(WorkerCmd::LoadProviders);
                worker.send(WorkerCmd::LoadMatrix);
                worker.send(WorkerCmd::LoadTraining);
            }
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
                if ui.button("Dismiss").small().ghost().clicked() {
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
                if ui.button("Dismiss").small().ghost().clicked() {
                    state.banner_info = None;
                }
            });
    }
}
