//! Reusable copy dropdown icon button for copying file path, title, or document code.

use cpui::{Align, IconName, Ui};

/// Draws an icon-only copy button with a dropdown menu containing path, title, and code actions.
///
/// Returns `(interacted, copied_notice)` so callers inside clickable rows can suppress row navigation
/// and display a concise feedback banner when an item is copied.
pub fn draw_copy_menu(
    ui: &mut Ui<'_>,
    doc_id: &str,
    title: &str,
    original_path: Option<&str>,
    align: Align,
) -> (bool, Option<String>) {
    let trigger = ui
        .button("Копировать")
        .icon(IconName::Copy)
        .outline()
        .small()
        .icon_only()
        .tooltip("Копировать путь, название или код")
        .response();

    let clean_path = original_path.map(str::trim).filter(|s| !s.is_empty());
    let clean_title = Some(title.trim()).filter(|s| !s.is_empty() && *s != "—");
    let mut item_clicked = false;
    let mut notice: Option<String> = None;

    ui.dropdown_menu(&trigger).align(align).children(|ui| {
        if ui
            .menu_item("Скопировать путь к файлу")
            .icon(IconName::Folder)
            .disabled(clean_path.is_none())
            .clicked()
            && let Some(path) = clean_path
        {
            ui.copy_text(path);
            notice = Some(format!("Скопирован путь к файлу: {path}"));
            item_clicked = true;
        }
        if ui
            .menu_item("Скопировать название")
            .icon(IconName::File)
            .disabled(clean_title.is_none())
            .clicked()
            && let Some(name) = clean_title
        {
            ui.copy_text(name);
            notice = Some(format!("Скопировано название: {name}"));
            item_clicked = true;
        }
        if ui
            .menu_item("Скопировать код")
            .icon(IconName::Code)
            .clicked()
        {
            ui.copy_text(doc_id);
            notice = Some(format!("Скопирован код: {doc_id}"));
            item_clicked = true;
        }
    });

    let interacted = trigger.clicked() || trigger.pressed() || item_clicked;
    (interacted, notice)
}
