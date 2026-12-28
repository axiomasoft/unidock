//! Full-screen Master document table with labeled dropdown filters, audit summary, and "Открыть →".

use cpui::{Align, Color, Ui};

use crate::state::{
    AppState, BackgroundWorker, StatusFilter, doc_title_display, format_audit_reason_ru,
};
use crate::views::copy_menu::draw_copy_menu;
use crate::views::{pill, status_colors, status_label_ru};

struct DocTableRow {
    doc_id: String,
    title: String,
    original_path: Option<String>,
    fmt: String,
    status: String,
    pages: usize,
    blocks: usize,
    gaps: usize,
    discs: usize,
    audit: Option<(bool, String)>,
}

pub fn draw_doc_list(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    let total_all = state.docs.len();
    let (all_cnt, silver_cnt, failed_cnt, gold_cnt, disputed_cnt) = state.status_counts_ext();
    let unique_formats = state.unique_format_counts();
    let status_opts = vec![
        (StatusFilter::All, format!("Все статусы ({all_cnt})")),
        (
            StatusFilter::Silver,
            format!("Ждут проверки ({silver_cnt})"),
        ),
        (
            StatusFilter::FailedAudit,
            format!("С ошибками ({failed_cnt})"),
        ),
        (StatusFilter::GoldVerified, format!("Эталоны ({gold_cnt})")),
        (
            StatusFilter::Disputed,
            format!("На разборе ({disputed_cnt})"),
        ),
    ];
    let mut format_opts = vec![(String::new(), format!("Все типы ({total_all})"))];
    for (ext, cnt) in &unique_formats {
        format_opts.push((ext.clone(), format!("{} ({cnt})", ext.to_uppercase())));
    }
    let has_filters = state.has_active_filters();
    let rows: Vec<DocTableRow> = state
        .filtered_docs()
        .into_iter()
        .map(|d| DocTableRow {
            doc_id: d.doc_id.clone(),
            title: doc_title_display(d),
            original_path: d.original_path.clone(),
            fmt: d.format.clone(),
            status: d.status.clone(),
            pages: d.pages,
            blocks: d.blocks,
            gaps: d.gaps,
            discs: d.discrepancies,
            audit: state
                .audit_row_for(&d.doc_id)
                .map(|r| (r.passed, format_audit_reason_ru(r))),
        })
        .collect();

    ui.column().fill().bg(t.background).children(|ui| {
        // Clean labeled dropdown filter bar above table
        ui.flow()
            .w_fill()
            .px(16)
            .py(10)
            .gap(12)
            .items_center()
            .bg(t.surface)
            .border(1, t.border)
            .children(|ui| {
                ui.row().gap(6).items_center().children(|ui| {
                    ui.text("Статус:").text_size(12).font_semibold().muted();
                    ui.select(&mut state.status_filter, &status_opts)
                        .small()
                        .w(218);
                });

                ui.row().gap(6).items_center().children(|ui| {
                    ui.text("Тип документа:")
                        .text_size(12)
                        .font_semibold()
                        .muted();
                    ui.select(&mut state.format_filter, &format_opts)
                        .small()
                        .w(176);
                });

                ui.text_input(&mut state.search_query)
                    .w(250)
                    .small()
                    .placeholder("Поиск по коду, названию...");

                if has_filters && ui.button("Сбросить").small().outline().clicked() {
                    state.status_filter = StatusFilter::All;
                    state.format_filter.clear();
                    state.search_query.clear();
                }

                ui.spacer();
                ui.text(format_args!("Показано: {} из {total_all}", rows.len()))
                    .text_size(12)
                    .muted();
            });

        // Table header row
        ui.row()
            .w_fill()
            .px(16)
            .py(8)
            .gap(12)
            .items_center()
            .bg(Color::hex(0x161B24))
            .border(1, t.border)
            .children(|ui| {
                ui.row().w(168).children(|ui| {
                    ui.text("Код").text_size(11).font_semibold().muted();
                });
                ui.row().w_fill().children(|ui| {
                    ui.text("Название / суть")
                        .text_size(11)
                        .font_semibold()
                        .muted();
                });
                ui.row().w(68).children(|ui| {
                    ui.text("Формат").text_size(11).font_semibold().muted();
                });
                ui.row().w(126).children(|ui| {
                    ui.text("Статус").text_size(11).font_semibold().muted();
                });
                ui.row().w(270).children(|ui| {
                    ui.text("Результат проверки")
                        .text_size(11)
                        .font_semibold()
                        .muted();
                });
                ui.row().w(148).children(|ui| {
                    ui.text("Стр. / Блоки / Расх.")
                        .text_size(11)
                        .font_semibold()
                        .muted();
                });
                ui.row().w(148).children(|_| {});
            });

        if state.list_loading && rows.is_empty() {
            ui.column().fill().center().children(|ui| {
                ui.text("Загрузка списка документов...").muted();
            });
            return;
        }
        if rows.is_empty() {
            ui.column().fill().center().gap(8).children(|ui| {
                ui.text("По выбранному фильтру документов нет.").muted();
                if ui.button("Сбросить фильтры").small().outline().clicked() {
                    state.status_filter = StatusFilter::All;
                    state.format_filter.clear();
                    state.search_query.clear();
                }
            });
            return;
        }

        let mut clicked_doc: Option<String> = None;
        let mut copied_notice: Option<String> = None;
        let selected = state.selected_doc_id.clone();
        ui.scroll().fill().children(|ui| {
            ui.column().w_fill().children(|ui| {
                for (idx, row) in rows.iter().enumerate() {
                    let is_sel = selected.as_deref() == Some(row.doc_id.as_str());
                    let bg = if is_sel {
                        Color::hex(0x1B2B44)
                    } else if idx % 2 == 0 {
                        Color::hex(0x11151D)
                    } else {
                        Color::hex(0x151A24)
                    };
                    let (sbg, sfg) = status_colors(&row.status);
                    let mut open_clicked = false;
                    let mut copy_interacted = false;
                    let (_, resp) = ui
                        .row()
                        .w_fill()
                        .px(16)
                        .py(9)
                        .gap(12)
                        .items_center()
                        .bg(bg)
                        .border(1, Color::hex(0x1E2532))
                        .children_with_response(|ui| {
                            ui.row().w(168).children(|ui| {
                                ui.text(row.doc_id.as_str()).text_size(12).font_semibold();
                            });
                            ui.row().w_fill().children(|ui| {
                                ui.text(truncate_chars(&row.title, 76)).text_size(12);
                            });
                            ui.row().w(68).children(|ui| {
                                pill(
                                    ui,
                                    &row.fmt.to_uppercase(),
                                    Color::hex(0x232B3A),
                                    Color::hex(0xDCE5F2),
                                );
                            });
                            ui.row().w(126).children(|ui| {
                                pill(ui, status_label_ru(&row.status), sbg, sfg);
                            });
                            ui.row().w(270).gap(6).items_center().children(|ui| {
                                if let Some((passed, reason)) = row.audit.as_ref() {
                                    let (abg, afg, albl) = if *passed {
                                        (Color::hex(0x143326), Color::hex(0x5BD390), "OK")
                                    } else {
                                        (Color::hex(0x471D25), Color::hex(0xFCA5A5), "FAIL")
                                    };
                                    pill(ui, albl, abg, afg);
                                    ui.text(truncate_chars(reason, 36))
                                        .text_size(11)
                                        .text_color(if *passed {
                                            Color::hex(0x94A3B8)
                                        } else {
                                            Color::hex(0xFECACA)
                                        });
                                } else {
                                    ui.text("Нет данных").text_size(11).muted();
                                }
                            });
                            ui.row().w(148).gap(6).items_center().children(|ui| {
                                ui.text(format_args!("{} / {}", row.pages, row.blocks))
                                    .text_size(12)
                                    .muted();
                                if row.discs > 0 {
                                    ui.text(format_args!("расх: {}", row.discs))
                                        .text_size(11)
                                        .text_color(Color::hex(0xFBBF24));
                                } else if row.gaps > 0 {
                                    ui.text(format_args!("проп: {}", row.gaps))
                                        .text_size(11)
                                        .text_color(Color::hex(0xFB7185));
                                } else {
                                    ui.text("/ 0").text_size(11).muted();
                                }
                            });
                            ui.row().w(148).gap(6).items_center().children(|ui| {
                                ui.spacer();
                                let (interacted, notice) = draw_copy_menu(
                                    ui,
                                    &row.doc_id,
                                    &row.title,
                                    row.original_path.as_deref(),
                                    Align::End,
                                );
                                copy_interacted = interacted;
                                if let Some(msg) = notice {
                                    copied_notice = Some(msg);
                                }
                                if ui.button("Открыть →").small().outline().clicked() {
                                    open_clicked = true;
                                }
                            });
                        });
                    if open_clicked || (resp.clicked() && !copy_interacted) {
                        clicked_doc = Some(row.doc_id.clone());
                    }
                }
            });
        });

        if let Some(msg) = copied_notice {
            state.set_info(msg);
        }
        if let Some(doc_id) = clicked_doc {
            state.open_doc(doc_id, worker);
        }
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
