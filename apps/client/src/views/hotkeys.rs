//! Keyboard shortcuts for fast Review Studio navigation (ignored while typing in text inputs).

use cpui::{Key, Shortcut, Ui};

use crate::state::{AppState, BackgroundWorker};
use crate::views::reviewer_dialog::REVIEWER_DIALOG_KEY;

pub fn handle_review_hotkeys(ui: &Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    if ui.is_dialog_open(REVIEWER_DIALOG_KEY) {
        return;
    }
    if ui.shortcut_pressed(Shortcut::new(Key::Escape)) {
        state.back_to_list();
    } else if ui.shortcut_pressed(Shortcut::new(Key::Up).alt()) {
        state.select_adjacent_doc(-1, worker);
    } else if ui.shortcut_pressed(Shortcut::new(Key::Down).alt()) {
        state.select_adjacent_doc(1, worker);
    } else if ui.shortcut_pressed(Shortcut::new(Key::PageUp)) {
        if state.is_libreoffice_print_active() {
            state.change_print_page(-1, worker);
        } else {
            state.change_page(-1, worker);
        }
    } else if ui.shortcut_pressed(Shortcut::new(Key::PageDown)) {
        if state.is_libreoffice_print_active() {
            state.change_print_page(1, worker);
        } else {
            state.change_page(1, worker);
        }
    } else if ui.shortcut_pressed(Shortcut::new('=').ctrl())
        || ui.shortcut_pressed(Shortcut::new('+').ctrl())
        || ui.shortcut_pressed(Shortcut::new('=').ctrl().shift())
    {
        state.zoom_step(1.25);
    } else if ui.shortcut_pressed(Shortcut::new('-').ctrl()) {
        state.zoom_step(0.8);
    } else if ui.shortcut_pressed(Shortcut::new('0').ctrl()) {
        state.viewport.reset_fit();
    } else if ui.shortcut_pressed(Shortcut::new('r').shift())
        || ui.shortcut_pressed(Shortcut::new('к').shift())
    {
        if state.uses_visual_canvas() {
            state.rotate_view(-90);
        }
    } else if ui.shortcut_pressed(Shortcut::new('r')) || ui.shortcut_pressed(Shortcut::new('к')) {
        if state.uses_visual_canvas() {
            state.rotate_view(90);
        }
    } else if ui.shortcut_pressed(Shortcut::new('b')) || ui.shortcut_pressed(Shortcut::new('и')) {
        state.viewport.show_overlays = !state.viewport.show_overlays;
        state.viewport.bump();
    }
}
