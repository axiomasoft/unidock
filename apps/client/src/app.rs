//! Root `cpui::App` wiring state, background worker, navigation, and views.

use std::path::PathBuf;
use std::time::Duration;

use cpui::{App, AppControl, Frame, Rect, ToastPosition, Ui};

use crate::api::ApiEndpoint;
use crate::settings::StudioSettings;
use crate::state::{AppState, BackgroundWorker, NavTab, ReviewScreen, ToastKind, WorkerCmd};
use crate::views::{
    audit_view, benchmarks_view, detail_view, doc_list, draw_top_bar, hotkeys, page_canvas,
    providers_view, reviewer_dialog, settings_view, training_view,
};

pub struct StudioApp {
    state: AppState,
    worker: BackgroundWorker,
    initialized: bool,
}

impl StudioApp {
    pub fn new(
        endpoint: ApiEndpoint,
        reviewer: String,
        tmp_dir: PathBuf,
        settings: StudioSettings,
        settings_path: Option<PathBuf>,
    ) -> Self {
        let label = endpoint.display_label();
        let worker = BackgroundWorker::spawn(endpoint);
        let state = AppState::new(label, reviewer, tmp_dir, settings, settings_path);
        Self {
            state,
            worker,
            initialized: false,
        }
    }
}

impl App for StudioApp {
    fn update(&mut self, app: &mut AppControl<'_>) {
        if !self.initialized {
            self.initialized = true;
            self.worker.set_waker(app.waker());
            self.state.list_loading = true;
            self.worker.send(WorkerCmd::LoadList);
            self.worker.send(WorkerCmd::LoadAudit);
            self.worker.send(WorkerCmd::LoadProviders);
            self.worker.send(WorkerCmd::LoadMatrix);
            self.worker.send(WorkerCmd::LoadTraining);
        }
        for evt in self.worker.drain() {
            self.state.apply_event(evt, &self.worker);
        }
        if app.windows().is_empty() {
            app.quit();
        }
    }

    fn ui(&mut self, ui: &mut Ui<'_>) {
        // Also drain inside ui() in case a repaint ran directly after an event.
        for evt in self.worker.drain() {
            self.state.apply_event(evt, &self.worker);
        }

        ui.set_toast_position(ToastPosition::BottomRight);

        ui.column().fill().children(|ui| {
            draw_top_bar(ui, &mut self.state, &self.worker);
            match self.state.tab {
                NavTab::Review => match self.state.review_screen {
                    ReviewScreen::List => {
                        doc_list::draw_doc_list(ui, &mut self.state, &self.worker);
                    }
                    ReviewScreen::Detail => {
                        hotkeys::handle_review_hotkeys(ui, &mut self.state, &self.worker);
                        detail_view::draw_detail_view(ui, &mut self.state, &self.worker);
                    }
                },
                NavTab::Providers => {
                    providers_view::draw_providers_view(ui, &mut self.state, &self.worker);
                }
                NavTab::Benchmarks => {
                    benchmarks_view::draw_benchmarks_view(ui, &mut self.state, &self.worker);
                }
                NavTab::Audit => {
                    audit_view::draw_audit_view(ui, &mut self.state, &self.worker);
                }
                NavTab::Training => {
                    training_view::draw_training_view(ui, &mut self.state, &self.worker);
                }
                NavTab::Settings => {
                    settings_view::draw_settings_view(ui, &mut self.state);
                }
            }
            reviewer_dialog::draw_reviewer_dialog(ui, &mut self.state, &self.worker);
        });

        for toast in self.state.pending_toasts.drain(..) {
            match toast.kind {
                ToastKind::Success => {
                    ui.toast(toast.message)
                        .success()
                        .duration(Duration::from_secs(6));
                }
                ToastKind::Error => {
                    ui.toast(toast.message)
                        .danger()
                        .duration(Duration::from_secs(8));
                }
            }
        }
    }

    fn paint(&mut self, tag: u32, frame: &mut Frame<'_>, rect: Rect) {
        if tag == page_canvas::PAGE_CANVAS_TAG {
            page_canvas::paint_page_canvas(&self.state, frame, rect);
        }
    }
}
