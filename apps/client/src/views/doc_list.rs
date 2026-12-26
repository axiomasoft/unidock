//! Left sidebar document list with Russian quick filter chips, search, and audit tags.

use cpui::{Color, Ui};

use crate::state::{AppState, BackgroundWorker, StatusFilter};
use crate::views::{pill, status_colors, status_label_ru};

struct DocCardRow {
    doc_id: String,
    fmt: String,
    status: String,
    pages: usize,
    blocks: usize,
    gaps: usize,
    discs: usize,
    audit_pass: Option<bool>,
}

pub fn draw_doc_list(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    let (all_cnt, silver_cnt, gold_cnt, disputed_cnt) = state.status_counts();
    let (_, pdf_total) = state.pdf_counts();
    let formats = state.available_formats();
    let rows: Vec<DocCardRow> = state
        .filtered_docs()
        .into_iter()
        .map(|d| DocCardRow {
            doc_id: d.doc_id.clone(),
            fmt: d.format.clone(),
            status: d.status.clone(),
            pages: d.pages,
            blocks: d.blocks,
            gaps: d.gaps,
            discs: d.discrepancies,
            audit_pass: state.audit_row_for(&d.doc_id).map(|r| r.passed),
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
                ui.text("Документы").font_semibold();
                ui.spacer();
                pill(
                    ui,
                    &format!("Показано: {}", rows.len()),
                    Color::hex(0x1E2532),
                    Color::hex(0x93C5FD),
                );
            });

            ui.text_input(&mut state.search_query)
                .w_fill()
                .small()
                .placeholder("Поиск по коду / формату...");

            // Quick filter chips with live counters
            ui.flow().w_fill().gap(4).children(|ui| {
                let is_all_chip =
                    state.status_filter == StatusFilter::All && state.format_filter.is_empty();
                let mut b_all = ui.button(format_args!("Все ({all_cnt})")).small();
                b_all = if is_all_chip {
                    b_all.primary()
                } else {
                    b_all.outline()
                };
                if b_all.clicked() {
                    state.status_filter = StatusFilter::All;
                    state.format_filter.clear();
                }

                let is_pdf_chip = state.format_filter.eq_ignore_ascii_case("pdf");
                let mut b_pdf = ui.button(format_args!("PDF ({pdf_total})")).small();
                b_pdf = if is_pdf_chip {
                    b_pdf.primary()
                } else {
                    b_pdf.outline()
                };
                if b_pdf.clicked() {
                    if is_pdf_chip {
                        state.format_filter.clear();
                    } else {
                        state.status_filter = StatusFilter::All;
                        state.format_filter = "pdf".into();
                    }
                }

                for (filt, label) in [
                    (
                        StatusFilter::Silver,
                        format!("Ждут проверки (silver) ({silver_cnt})"),
                    ),
                    (
                        StatusFilter::GoldVerified,
                        format!("Эталоны (gold) ({gold_cnt})"),
                    ),
                    (
                        StatusFilter::Disputed,
                        format!("Спорные (disputed) ({disputed_cnt})"),
                    ),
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
                ui.flow().w_fill().gap(3).children(|ui| {
                    let mut any_btn = ui.button("все форматы").small();
                    any_btn = if state.format_filter.is_empty() {
                        any_btn.primary()
                    } else {
                        any_btn.ghost()
                    };
                    if any_btn.clicked() {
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

            if state.list_loading && rows.is_empty() {
                ui.text("Загрузка списка документов...").muted().text_sm();
            } else if rows.is_empty() {
                ui.text("Нет документов по выбранному фильтру")
                    .muted()
                    .text_sm();
            }

            let mut clicked_doc: Option<String> = None;
            let selected = state.selected_doc_id.clone();
            ui.scroll().fill().children(|ui| {
                ui.column().w_fill().gap(4).children(|ui| {
                    for row in &rows {
                        let is_sel = selected.as_deref() == Some(row.doc_id.as_str());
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
                        let (sbg, sfg) = status_colors(&row.status);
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
                                    ui.text(row.doc_id.as_str()).text_size(12).font_semibold();
                                    ui.spacer();
                                    pill(
                                        ui,
                                        &row.fmt.to_uppercase(),
                                        Color::hex(0x252A36),
                                        Color::hex(0xE2E8F0),
                                    );
                                });
                                ui.flow().w_fill().gap(4).items_center().children(|ui| {
                                    pill(ui, status_label_ru(&row.status), sbg, sfg);
                                    if let Some(passed) = row.audit_pass {
                                        let (abg, afg, albl) = if passed {
                                            (Color::hex(0x163125), Color::hex(0x6EE7B7), "PASS")
                                        } else {
                                            (Color::hex(0x3B1D24), Color::hex(0xFCA5A5), "FAIL")
                                        };
                                        pill(ui, albl, abg, afg);
                                    }
                                    ui.text(format_args!("{} стр · {} бл.", row.pages, row.blocks))
                                        .muted()
                                        .text_size(11);
                                    if row.gaps > 0 {
                                        ui.text(format_args!("gap:{}", row.gaps))
                                            .text_size(10)
                                            .text_color(Color::hex(0xFB7185));
                                    }
                                    if row.discs > 0 {
                                        ui.text(format_args!("расх:{}", row.discs))
                                            .text_size(10)
                                            .text_color(Color::hex(0xFBBF24));
                                    }
                                });
                            });
                        if resp.clicked() {
                            clicked_doc = Some(row.doc_id.clone());
                        }
                    }
                });
            });

            if let Some(doc_id) = clicked_doc {
                state.open_doc(doc_id, worker);
            }
        });
}
