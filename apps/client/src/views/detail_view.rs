//! Full-screen Master-Detail detail view with breadcrumb bar, navigation, preview, and inspector.

use cpui::{Align, Color, Ui};

use crate::state::{AppState, BackgroundWorker, doc_title_display};
use crate::views::copy_menu::draw_copy_menu;
use crate::views::{inspector, page_canvas, pill, status_colors, status_label_ru};

pub fn draw_detail_view(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    let doc_code = state
        .selected_doc_id
        .clone()
        .or_else(|| state.active_doc.as_ref().map(|d| d.doc_id.clone()))
        .unwrap_or_else(|| "Документ".into());
    let list_meta = state.docs.iter().find(|d| d.doc_id == doc_code);
    let title = list_meta.map(doc_title_display).unwrap_or_default();
    let original_path = state
        .active_doc
        .as_ref()
        .and_then(|d| d.original_path.clone())
        .or_else(|| list_meta.and_then(|d| d.original_path.clone()));
    let fmt = state
        .active_doc
        .as_ref()
        .map(|d| d.format.clone())
        .or_else(|| list_meta.map(|d| d.format.clone()))
        .unwrap_or_default();
    let status = state
        .active_doc
        .as_ref()
        .map(|d| d.snapshot.status.clone())
        .or_else(|| list_meta.map(|d| d.status.clone()))
        .unwrap_or_else(|| "silver".into());
    let (sbg, sfg) = status_colors(&status);
    let pos = state.active_doc_position();

    ui.column().fill().children(|ui| {
        // Detail navigation header
        ui.row()
            .w_fill()
            .px(14)
            .py(9)
            .gap(10)
            .items_center()
            .bg(Color::hex(0x141923))
            .border(1, t.border)
            .children(|ui| {
                if ui.button("← К списку").small().outline().clicked() {
                    state.back_to_list();
                }
                let (_interacted, copied_notice) = draw_copy_menu(
                    ui,
                    &doc_code,
                    &title,
                    original_path.as_deref(),
                    Align::Start,
                );
                if let Some(msg) = copied_notice {
                    state.set_info(msg);
                }
                ui.vertical_separator();
                ui.text(doc_code.as_str()).text_size(14).font_bold();
                if !fmt.is_empty() {
                    pill(
                        ui,
                        &fmt.to_uppercase(),
                        Color::hex(0x232B3A),
                        Color::hex(0xDCE5F2),
                    );
                }
                pill(ui, status_label_ru(&status), sbg, sfg);
                if !title.is_empty() && title != "—" {
                    ui.text(truncate_chars(&title, 72)).text_size(12).muted();
                }
                ui.spacer();
                if let Some((idx, total)) = pos {
                    ui.text(format_args!("Документ {idx} из {total}"))
                        .text_size(12)
                        .muted();
                }
                if ui.button("← Пред.").small().ghost().clicked() {
                    state.select_adjacent_doc(-1, worker);
                }
                if ui.button("След. →").small().outline().clicked() {
                    state.select_adjacent_doc(1, worker);
                }
            });

        // Two-pane body: wide preview left, structured content & decision bar right
        let mut canvas_w = state.canvas_width;
        ui.resizable(&mut canvas_w)
            .min(360)
            .min_rest(380)
            .first(|ui| {
                page_canvas::draw_page_pane(ui, state, worker);
            })
            .second(|ui| {
                inspector::draw_inspector(ui, state, worker);
            });
        state.canvas_width = canvas_w;
    });
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    let mut iter = text.chars();
    let head: String = iter.by_ref().take(max_chars).collect();
    if iter.next().is_some() {
        format!("{head}…")
    } else {
        head
    }
}
