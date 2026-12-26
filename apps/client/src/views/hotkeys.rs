//! Keyboard shortcuts for fast Review Studio navigation (ignored while typing in text inputs).

use cpui::{Key, Shortcut, Ui};

use crate::state::{AppState, BackgroundWorker};

pub fn handle_review_hotkeys(ui: &Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    if ui.shortcut_pressed(Shortcut::new(Key::Up).alt()) {
        state.select_adjacent_doc(-1, worker);
    } else if ui.shortcut_pressed(Shortcut::new(Key::Down).alt()) {
        state.select_adjacent_doc(1, worker);
    } else if ui.shortcut_pressed(Shortcut::new(Key::PageUp)) {
        state.change_page(-1, worker);
    } else if ui.shortcut_pressed(Shortcut::new(Key::PageDown)) {
        state.change_page(1, worker);
    } else if ui.shortcut_pressed(Shortcut::new('=').ctrl())
        || ui.shortcut_pressed(Shortcut::new('+').ctrl())
        || ui.shortcut_pressed(Shortcut::new('=').ctrl().shift())
    {
        state.zoom_step(1.25);
    } else if ui.shortcut_pressed(Shortcut::new('-').ctrl()) {
        state.zoom_step(0.8);
    } else if ui.shortcut_pressed(Shortcut::new('0').ctrl()) {
        state.viewport.reset_fit();
    } else if ui.shortcut_pressed(Shortcut::new('b')) || ui.shortcut_pressed(Shortcut::new('и')) {
        state.viewport.show_overlays = !state.viewport.show_overlays;
        state.viewport.bump();
    }
}
