//! Unobtrusive modal prompt for reviewer name, triggered only when saving edits or decisions.

use cpui::Ui;

use crate::state::{AppState, BackgroundWorker};

pub const REVIEWER_DIALOG_KEY: &str = "reviewer_prompt";

pub fn draw_reviewer_dialog(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    if state.open_reviewer_dialog {
        state.open_reviewer_dialog = false;
        ui.open_dialog(REVIEWER_DIALOG_KEY);
    }

    let mut save = false;
    let mut cancel = false;
    let has_pending = state.pending_reviewer_action.is_some();

    ui.dialog(REVIEWER_DIALOG_KEY)
        .title("Имя ревьюера")
        .children(|ui| {
            ui.column().w(360).gap(12).children(|ui| {
                ui.text(if has_pending {
                    "Укажите имя перед сохранением — оно запишется в историю проверки документа."
                } else {
                    "Укажите имя — оно будет использоваться при сохранении правок и решений."
                })
                .text_sm()
                .muted();

                ui.text_input(&mut state.reviewer_draft)
                    .w_fill()
                    .autofocus()
                    .placeholder("Например: Иван Петров");

                let can_save = !state.reviewer_draft.trim().is_empty();
                ui.row().w_fill().gap(8).items_center().children(|ui| {
                    ui.spacer();
                    if ui.button("Отмена").outline().clicked() {
                        cancel = true;
                    }
                    let btn_label = if has_pending {
                        "Сохранить и продолжить"
                    } else {
                        "Сохранить"
                    };
                    if ui.button(btn_label).primary().disabled(!can_save).clicked() {
                        save = true;
                    }
                });
            });
        });

    if ui.dialog_dismissed(REVIEWER_DIALOG_KEY) || cancel {
        state.pending_reviewer_action = None;
        if cancel {
            ui.close_dialog(REVIEWER_DIALOG_KEY);
        }
        return;
    }

    if save {
        let trimmed = state.reviewer_draft.trim().to_string();
        if !trimmed.is_empty() {
            state.reviewer = trimmed;
            ui.close_dialog(REVIEWER_DIALOG_KEY);
            state.dispatch_pending_reviewer_action(worker);
        }
    }
}
