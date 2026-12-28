//! Right pane: metadata, latest audit card, Readable/Edit switch, blocks, tables, pinned decision bar.

use std::collections::BTreeSet;

use cpui::{Color, Ui};

use crate::api::SnapshotBlock;
use crate::state::{
    AppState, BackgroundWorker, DocViewMode, InspectorMode, format_audit_reason_ru,
    is_spreadsheet_format,
};
use crate::views::block_editor::draw_editors;
use crate::views::decision_bar::draw_decision_bar;
use crate::views::table_grid::draw_table_grid;
use crate::views::{
    pill, role_label_ru, status_colors, status_label_ru, value_state_colors, value_state_label_ru,
};

pub fn draw_inspector(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    let Some(doc) = state.active_doc.clone() else {
        ui.column().fill().bg(t.surface).center().children(|ui| {
            ui.text("Документ не выбран").muted();
        });
        return;
    };

    let snap = &doc.snapshot;
    let discs = snap.provenance.discrepancies.len();
    let (sbg, sfg) = status_colors(&snap.status);
    let audit_row = state.audit_row_for(&doc.doc_id).cloned();
    let audit_failed = audit_row.as_ref().is_some_and(|r| !r.passed);
    let active_blocks: Vec<SnapshotBlock> = state
        .active_page()
        .map(|p| p.blocks.clone())
        .unwrap_or_default();
    let gap_block_ids: Vec<(String, String)> = active_blocks
        .iter()
        .filter(|b| b.value_state.as_deref() == Some("gap") || b.role == "unreadable")
        .map(|b| (b.block_id.clone(), b.text.clone()))
        .collect();

    ui.column()
        .fill()
        .bg(t.surface)
        .border(1, t.border)
        .p(10)
        .gap(8)
        .children(|ui| {
            // Document metadata + latest audit summary card
            ui.card().w_fill().p(10).gap(5).children(|ui| {
                ui.flow().w_fill().items_center().gap(6).children(|ui| {
                    ui.heading(&doc.doc_id).text_size(14);
                    pill(
                        ui,
                        &doc.format.to_uppercase(),
                        Color::hex(0x252A36),
                        Color::hex(0xE2E8F0),
                    );
                    pill(ui, status_label_ru(&snap.status), sbg, sfg);
                    if snap.provenance.human_verified {
                        pill(
                            ui,
                            "подтверждён человеком",
                            Color::hex(0x163829),
                            Color::hex(0x52D18A),
                        );
                    }
                    ui.spacer();
                    ui.text(format_args!("расхождений: {discs}"))
                        .text_size(11)
                        .muted();
                });
                ui.text(format_args!(
                    "Семейство: {} · когорта: {} · источник: {}",
                    snap.family_id,
                    snap.cohort,
                    snap.provenance
                        .model
                        .as_deref()
                        .unwrap_or(&snap.provenance.generator),
                ))
                .text_size(11)
                .muted();
                if let Some(rev) = snap.provenance.reviewer.as_deref() {
                    ui.text(format_args!(
                        "Проверил: {rev} ({})",
                        snap.provenance.reviewed_at.as_deref().unwrap_or("-")
                    ))
                    .text_size(11)
                    .muted();
                }
                if let Some(ar) = audit_row.as_ref() {
                    let (abg, afg, albl) = if ar.passed {
                        (
                            Color::hex(0x163829),
                            Color::hex(0x52D18A),
                            "Автопроверка: OK",
                        )
                    } else {
                        (
                            Color::hex(0x471E24),
                            Color::hex(0xF87171),
                            "Автопроверка: ошибка",
                        )
                    };
                    ui.flow().w_fill().gap(6).items_center().children(|ui| {
                        pill(ui, albl, abg, afg);
                        ui.text(format_audit_reason_ru(ar))
                            .text_size(11)
                            .text_color(if ar.passed {
                                Color::hex(0x94A3B8)
                            } else {
                                Color::hex(0xFECACA)
                            });
                    });
                    ui.text(format_args!(
                        "Совпало: {} · пропущено: {} · лишних: {} · IoU: {}",
                        ar.matched,
                        ar.missing_blocks,
                        ar.extra_blocks,
                        ar.page_set_iou
                            .map(|v| format!("{v:.3}"))
                            .unwrap_or_else(|| "—".into()),
                    ))
                    .text_size(10)
                    .muted();
                }
            });

            // Quick jump strip for problematic blocks on the active page
            if !gap_block_ids.is_empty() {
                let mut jump_id: Option<String> = None;
                ui.card().w_fill().p(8).gap(4).children(|ui| {
                    ui.text(format_args!(
                        "Проблемные места на странице ({}):",
                        gap_block_ids.len()
                    ))
                    .text_size(11)
                    .font_semibold()
                    .text_color(Color::hex(0xFB7185));
                    ui.flow().w_fill().gap(4).children(|ui| {
                        for (bid, txt) in &gap_block_ids {
                            let short = if txt.chars().count() > 28 {
                                format!("{bid}: {}…", txt.chars().take(28).collect::<String>())
                            } else {
                                format!("{bid}: {txt}")
                            };
                            if ui.button(short).small().outline().clicked() {
                                jump_id = Some(bid.clone());
                            }
                        }
                    });
                });
                if let Some(id) = jump_id {
                    state.select_block_by_id(&id);
                }
            }

            // Mode switcher: Readable vs Edit (+ snapshot sheet/page stepper for non-visual multi-page docs)
            let total_pages = state.total_pages();
            let page_noun = if is_spreadsheet_format(&doc.format) {
                "Лист"
            } else {
                "Стр."
            };
            let is_lo_with_overlays =
                state.is_libreoffice_print_active() && state.orig_preview.print_overlays.is_some();
            let page_filter = state.active_print_page_block_rows();
            let hidden_count = active_blocks
                .iter()
                .filter(|b| b.visibility == "hidden")
                .count();
            let visible_blocks: Vec<SnapshotBlock> = active_blocks
                .iter()
                .filter(|b| {
                    if b.visibility == "hidden" && !state.orig_preview.show_hidden_blocks {
                        return false;
                    }
                    match page_filter.as_ref() {
                        Some(map) => map.contains_key(&b.block_id),
                        None => true,
                    }
                })
                .cloned()
                .collect();

            ui.flow().w_fill().items_center().gap(8).children(|ui| {
                ui.segmented(&mut state.inspector_mode)
                    .small()
                    .children(|g| {
                        g.item(InspectorMode::Readable, "Читаемый вид");
                        g.item(InspectorMode::Edit, "Редактирование");
                    });
                if is_lo_with_overlays {
                    ui.vertical_separator();
                    ui.segmented(&mut state.orig_preview.doc_view_mode)
                        .small()
                        .children(|g| {
                            g.item(DocViewMode::ByPrintPage, "Постранично");
                            g.item(DocViewMode::Unified, "Единый документ");
                        });
                }
                if !doc.is_visual && total_pages > 1 {
                    ui.vertical_separator();
                    if ui
                        .button("←")
                        .small()
                        .disabled(state.page_no <= 1)
                        .clicked()
                    {
                        state.change_page(-1, worker);
                    }
                    ui.text(format_args!(
                        "{page_noun} {} / {total_pages}",
                        state.page_no
                    ))
                    .text_size(11);
                    if ui
                        .button("→")
                        .small()
                        .disabled(state.page_no >= total_pages)
                        .clicked()
                    {
                        state.change_page(1, worker);
                    }
                }
                if hidden_count > 0 {
                    let h_lbl = if state.orig_preview.show_hidden_blocks {
                        format!("Скрытые ({hidden_count}): ВКЛ")
                    } else {
                        format!("Скрытые ({hidden_count}): ВЫКЛ")
                    };
                    if ui.button(h_lbl).small().outline().clicked() {
                        state.orig_preview.show_hidden_blocks =
                            !state.orig_preview.show_hidden_blocks;
                    }
                }
                ui.spacer();
                if let Some((hr_bid, hr)) = state.viewport.hovered_row.as_ref() {
                    pill(
                        ui,
                        &format!("{hr_bid} · стр. {}", hr + 1),
                        Color::hex(0x16384F),
                        Color::hex(0x7DD3FC),
                    );
                } else if let Some(hid) = state.viewport.hovered_block_id.as_deref() {
                    pill(ui, hid, Color::hex(0x16384F), Color::hex(0x7DD3FC));
                }
                ui.text(format_args!("Блоков: {}", visible_blocks.len()))
                    .text_size(11)
                    .muted();
            });

            // Main scrollable body (blocks & tables or editor)
            let (mut hov_id, mut hov_row, mut scroll_hit, mut clicked_blk) =
                (None, None, None, None);
            let (_, scroll_resp) = ui.scroll().fill().children_with_response(|ui| {
                ui.column().w_fill().gap(6).children(|ui| {
                    if state.inspector_mode == InspectorMode::Edit {
                        draw_editors(ui, state, worker, &doc.doc_id);
                    }
                    if visible_blocks.is_empty() {
                        ui.text("На этой странице нет видимых извлечённых блоков.")
                            .text_sm()
                            .muted();
                    }
                    for blk in &visible_blocks {
                        let rfilter: Option<&BTreeSet<usize>> = page_filter
                            .as_ref()
                            .and_then(|m| m.get(&blk.block_id))
                            .and_then(|opt| opt.as_ref());
                        let (h, hr, r, c) = draw_block_card(ui, state, worker, blk, rfilter);
                        if h {
                            hov_id = Some(blk.block_id.clone());
                        }
                        if let Some(row_idx) = hr {
                            hov_row = Some((blk.block_id.clone(), row_idx));
                        }
                        if state.viewport.scroll_to_block_id.as_deref()
                            == Some(blk.block_id.as_str())
                        {
                            scroll_hit = Some(r);
                        }
                        if c {
                            clicked_blk = Some(blk.clone());
                        }
                    }
                });
            });
            if hov_id != state.viewport.inspector_hovered_block_id
                || hov_row != state.viewport.inspector_hovered_row
            {
                state.viewport.inspector_hovered_block_id = hov_id;
                state.viewport.inspector_hovered_row = hov_row;
                state.viewport.bump();
            }
            if let Some(card_rect) = scroll_hit
                && card_rect.h > 0.0
            {
                let cur_y = ui.scroll_offset(&scroll_resp);
                let target_y = (cur_y + card_rect.y - scroll_resp.rect().y - 8.0).max(0.0);
                ui.set_scroll_offset(&scroll_resp, target_y);
                state.viewport.scroll_to_block_id = None;
            }
            if let Some(blk) = clicked_blk {
                state.select_block(&blk);
                state.jump_to_block_print_page(&blk.block_id, worker);
            }

            // Pinned bottom decision bar (never scrolls off-screen)
            draw_decision_bar(ui, state, worker, &doc, audit_failed);
        });
}

fn draw_block_card(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    worker: &BackgroundWorker,
    blk: &SnapshotBlock,
    row_filter: Option<&BTreeSet<usize>>,
) -> (bool, Option<usize>, cpui::Rect, bool) {
    let mut table_hov_row: Option<usize> = None;
    let t = ui.theme();
    let is_sel = state.viewport.selected_block_id.as_deref() == Some(blk.block_id.as_str());
    let is_hov = state.viewport.hovered_block_id.as_deref() == Some(blk.block_id.as_str());
    let is_gap = blk.value_state.as_deref() == Some("gap") || blk.role == "unreadable";
    let border = if is_sel {
        Color::hex(0x3B82F6)
    } else if is_hov {
        Color::hex(0x38BDF8)
    } else if is_gap {
        Color::hex(0x7F1D1D)
    } else {
        t.border
    };
    let bg = if is_sel {
        Color::hex(0x1B2638)
    } else if is_hov {
        Color::hex(0x16293B)
    } else if blk.role == "stamp" || blk.role == "signature" {
        Color::hex(0x1E1A2B)
    } else if is_gap {
        Color::hex(0x281519)
    } else {
        Color::hex(0x151820)
    };

    let (_, resp) = ui
        .column()
        .w_fill()
        .p(8)
        .gap(4)
        .rounded(5)
        .bg(bg)
        .border(1, border)
        .children_with_response(|ui| {
            ui.flow().w_fill().gap(4).items_center().children(|ui| {
                ui.text(&blk.block_id).text_size(11).font_semibold();
                pill(
                    ui,
                    role_label_ru(&blk.role),
                    Color::hex(0x252A36),
                    Color::hex(0xCBD5E1),
                );
                if blk.criticality == "critical" {
                    pill(
                        ui,
                        "числовой / важный",
                        Color::hex(0x452A11),
                        Color::hex(0xFBBF24),
                    );
                }
                if blk.visibility != "visible" {
                    pill(ui, "Скрытый", Color::hex(0x31234A), Color::hex(0xC4B5FD));
                }
                if let Some(vs) = blk.value_state.as_deref()
                    && vs != "present"
                {
                    let (vbg, vfg) = value_state_colors(vs);
                    pill(ui, value_state_label_ru(vs), vbg, vfg);
                }
                if let Some(addr) = blk.address_ref.as_deref() {
                    ui.text(addr).text_size(10).muted();
                }
            });

            if blk.table.is_none() {
                if blk.text.is_empty() {
                    ui.text("\"\" (пустой текст)").text_size(11).muted();
                } else {
                    let mut txt = ui.text(&blk.text).selectable();
                    txt = match blk.role.as_str() {
                        "title" => txt.text_size(15).font_bold(),
                        "header" => txt.text_size(13).font_semibold(),
                        "footnote" => txt.text_size(11).muted(),
                        _ => txt.text_size(12),
                    };
                    let _ = txt;
                }
            }
            if let Some(tbl) = blk.table.as_ref() {
                table_hov_row = draw_table_grid(ui, state, worker, &blk.block_id, tbl, row_filter);
            }
        });
    (resp.hovered(), table_hov_row, resp.rect(), resp.clicked())
}
