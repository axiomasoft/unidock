//! Left sidebar document list with status/format filters and search.

use cpui::{Color, Ui};

use crate::state::{AppState, BackgroundWorker, StatusFilter, WorkerCmd};
use crate::views::{pill, status_colors};

pub fn draw_doc_list(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    let total = state.docs.len();
    let approved = state.approved_count;
    let formats = state.available_formats();
    let filtered_ids: Vec<(String, String, String, usize, usize, usize, bool)> = state
        .filtered_docs()
        .into_iter()
        .map(|d| {
            (
                d.doc_id.clone(),
                d.format.clone(),
                d.status.clone(),
                d.pages,
                d.gaps,
                d.discrepancies,
                d.human_verified,
            )
        })
        .collect();

    ui.column()
        .fill()
        .bg(t.surface)
        .border(1, t.border)
        .p(8)
        .gap(8)
        .children(|ui| {
            ui.row().w_fill().items_center().gap(6).children(|ui| {
                ui.text("Documents").font_semibold();
                ui.spacer();
                pill(
                    ui,
                    &format!("{approved}/{total} gold"),
                    Color::hex(0x163829),
                    Color::hex(0x52D18A),
                );
            });

            ui.text_input(&mut state.search_query)
                .w_fill()
                .small()
                .placeholder("Search doc_id / family...");

            ui.flow().w_fill().gap(4).children(|ui| {
                for (filt, label) in [
                    (StatusFilter::All, "All"),
                    (StatusFilter::Silver, "silver"),
                    (StatusFilter::GoldVerified, "gold"),
                    (StatusFilter::Disputed, "disputed"),
                ] {
                    let mut btn = ui.button(label).small();
                    btn = if state.status_filter == filt {
                        btn.primary()
                    } else {
                        btn.outline()
                    };
                    if btn.clicked() {
                        state.status_filter = filt;
                    }
                }
            });

            if !formats.is_empty() {
                ui.flow().w_fill().gap(4).children(|ui| {
                    let mut all_btn = ui.button("any").small();
                    all_btn = if state.format_filter.is_empty() {
                        all_btn.primary()
                    } else {
                        all_btn.ghost()
                    };
                    if all_btn.clicked() {
                        state.format_filter.clear();
                    }
                    for fmt in &formats {
                        let active = state.format_filter.eq_ignore_ascii_case(fmt);
                        let mut b = ui.button(fmt.as_str()).small();
                        b = if active { b.primary() } else { b.ghost() };
                        if b.clicked() {
                            state.format_filter = if active { String::new() } else { fmt.clone() };
                        }
                    }
                });
            }

            if state.list_loading && filtered_ids.is_empty() {
                ui.text("Loading documents...").muted().text_sm();
            } else if filtered_ids.is_empty() {
                ui.text("No matching documents").muted().text_sm();
            }

            let mut clicked_doc: Option<String> = None;
            let selected = state.selected_doc_id.clone();
            ui.scroll().fill().children(|ui| {
                ui.column().w_fill().gap(4).children(|ui| {
                    for (doc_id, fmt, status, pages, gaps, discs, human_ok) in &filtered_ids {
                        let is_sel = selected.as_deref() == Some(doc_id.as_str());
                        let bg = if is_sel {
                            Color::hex(0x1E3A5F)
                        } else {
                            Color::hex(0x161920)
                        };
                        let border = if is_sel {
                            Color::hex(0x3B82F6)
                        } else {
                            t.border
                        };
                        let (sbg, sfg) = status_colors(status);
                        let (_, resp) = ui
                            .column()
                            .w_fill()
                            .p(6)
                            .gap(3)
                            .rounded(5)
                            .bg(bg)
                            .border(1, border)
                            .children_with_response(|ui| {
                                ui.row().w_fill().items_center().gap(4).children(|ui| {
                                    ui.text(doc_id.as_str()).text_size(12).font_semibold();
                                    ui.spacer();
                                    pill(
                                        ui,
                                        &fmt.to_uppercase(),
                                        Color::hex(0x252A36),
                                        Color::hex(0xE2E8F0),
                                    );
                                });
                                ui.row().w_fill().items_center().gap(4).children(|ui| {
                                    let st_label = if *human_ok && status == "gold_verified" {
                                        "gold_verified"
                                    } else {
                                        status.as_str()
                                    };
                                    pill(ui, st_label, sbg, sfg);
                                    ui.text(format_args!("{pages}p")).muted().text_size(11);
                                    if *gaps > 0 {
                                        ui.text(format_args!("g:{gaps}"))
                                            .text_size(11)
                                            .text_color(Color::hex(0xFB7185));
                                    }
                                    if *discs > 0 {
                                        ui.text(format_args!("d:{discs}"))
                                            .text_size(11)
                                            .text_color(Color::hex(0xFBBF24));
                                    }
                                });
                            });
                        if resp.clicked() {
                            clicked_doc = Some(doc_id.clone());
                        }
                    }
                });
            });

            if let Some(doc_id) = clicked_doc {
                state.selected_doc_id = Some(doc_id.clone());
                state.page_no = 1;
                state.doc_loading = true;
                state.page_bitmap = None;
                state.render_error = None;
                state.block_edit = None;
                state.cell_edit = None;
                worker.send(WorkerCmd::LoadDoc { doc_id });
            }
        });
}
