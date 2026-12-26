//! Right pane: metadata, latest audit card, Readable/Edit switch, blocks, tables, pinned decision bar.

use cpui::{Color, Ui};

use crate::api::{AmendmentEdit, AmendmentRequest, SnapshotBlock};
use crate::state::{AppState, BackgroundWorker, InspectorMode, WorkerCmd};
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
    let reviewer_ok = state.has_reviewer();
    let (sbg, sfg) = status_colors(&snap.status);
    let audit_row = state.audit_row_for(&doc.doc_id).cloned();
    let audit_failed = audit_row.as_ref().is_some_and(|r| !r.passed);
    let active_blocks: Vec<SnapshotBlock> = state
        .active_page()
        .map(|p| p.blocks.clone())
        .unwrap_or_default();

    ui.column()
        .fill()
        .bg(t.surface)
        .border(1, t.border)
        .p(8)
        .gap(6)
        .children(|ui| {
            // Document metadata + latest audit summary card
            ui.card().w_fill().p(8).gap(4).children(|ui| {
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
                    ui.text(format_args!("cohort: {}", snap.cohort))
                        .text_size(11)
                        .muted();
                });
                ui.text(format_args!(
                    "family_id={} | источник: {} / {} | расхождений={discs}",
                    snap.family_id,
                    snap.provenance.generator,
                    snap.provenance.model.as_deref().unwrap_or("-"),
                ))
                .text_size(11)
                .muted();
                if let Some(rev) = snap.provenance.reviewer.as_deref() {
                    ui.text(format_args!(
                        "проверил: {rev} ({})",
                        snap.provenance.reviewed_at.as_deref().unwrap_or("-")
                    ))
                    .text_size(11)
                    .muted();
                }
                if let Some(ar) = audit_row.as_ref() {
                    let teds = if ar.topology_diffs == 0 {
                        1.0
                    } else {
                        (1.0 - 0.25 * ar.topology_diffs as f64).max(0.0)
                    };
                    let (abg, afg, albl) = if ar.passed {
                        (Color::hex(0x163829), Color::hex(0x52D18A), "Аудит: PASS")
                    } else {
                        (Color::hex(0x471E24), Color::hex(0xF87171), "Аудит: FAIL")
                    };
                    ui.flow().w_fill().gap(6).items_center().children(|ui| {
                        pill(ui, albl, abg, afg);
                        ui.text(format_args!(
                            "matched={} missing={} extra={} IoU={} TEDS={teds:.2} CDM={}",
                            ar.matched,
                            ar.missing_blocks,
                            ar.extra_blocks,
                            ar.page_set_iou
                                .map(|v| format!("{v:.3}"))
                                .unwrap_or_else(|| "-".into()),
                            ar.cdm
                                .map(|v| format!("{v:.3}"))
                                .unwrap_or_else(|| "-".into()),
                        ))
                        .text_size(11)
                        .muted();
                    });
                    if !ar.native_gaps.is_empty() {
                        ui.text(format_args!("gaps: {}", ar.native_gaps.join(", ")))
                            .text_size(10)
                            .text_color(Color::hex(0xFB7185));
                    }
                }
            });

            // Mode switcher: Readable vs Edit
            ui.row().w_fill().items_center().gap(8).children(|ui| {
                ui.segmented(&mut state.inspector_mode)
                    .small()
                    .children(|g| {
                        g.item(InspectorMode::Readable, "Читаемый вид");
                        g.item(InspectorMode::Edit, "Редактирование");
                    });
                ui.spacer();
                ui.text(format_args!("Блоков на странице: {}", active_blocks.len()))
                    .text_size(11)
                    .muted();
            });

            // Main scrollable body (blocks & tables or editor)
            ui.scroll().fill().children(|ui| {
                ui.column().w_fill().gap(6).children(|ui| {
                    if state.inspector_mode == InspectorMode::Edit {
                        draw_editors(ui, state, worker, &doc.doc_id, reviewer_ok);
                    }
                    if active_blocks.is_empty() {
                        ui.text("На этой странице нет извлечённых блоков.")
                            .text_sm()
                            .muted();
                    }
                    for blk in &active_blocks {
                        draw_block_card(ui, state, blk);
                    }
                });
            });

            // Pinned bottom decision bar (never scrolls off-screen)
            draw_decision_bar(ui, state, worker, &doc, audit_failed);
        });
}

fn draw_block_card(ui: &mut Ui<'_>, state: &mut AppState, blk: &SnapshotBlock) {
    let t = ui.theme();
    let is_sel = state.viewport.selected_block_id.as_deref() == Some(blk.block_id.as_str());
    let is_gap = blk.value_state.as_deref() == Some("gap") || blk.role == "unreadable";
    let border = if is_sel {
        Color::hex(0x3B82F6)
    } else if is_gap {
        Color::hex(0x7F1D1D)
    } else {
        t.border
    };
    let bg = if is_sel {
        Color::hex(0x1B2638)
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
                    pill(
                        ui,
                        "hidden (скрытый)",
                        Color::hex(0x31234A),
                        Color::hex(0xC4B5FD),
                    );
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
                draw_table_grid(ui, state, &blk.block_id, tbl.rows, tbl.cols, &tbl.cells);
            }
        });
    if resp.clicked() {
        state.select_block(blk);
    }
}

fn draw_editors(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    worker: &BackgroundWorker,
    doc_id: &str,
    reviewer_ok: bool,
) {
    let page = state.page_no;
    let reviewer = state.reviewer.trim().to_string();

    if let Some(buf) = state.cell_edit.as_mut() {
        let mut save_req: Option<AmendmentRequest> = None;
        let mut close = false;
        ui.card().w_fill().p(8).gap(6).children(|ui| {
            ui.row().w_fill().items_center().gap(6).children(|ui| {
                ui.text(format_args!(
                    "Редактор ячейки: {} r{}c{}",
                    buf.block_id, buf.row, buf.col
                ))
                .text_size(12)
                .font_semibold();
                ui.spacer();
                if ui.button("Закрыть").small().ghost().clicked() {
                    close = true;
                }
            });
            ui.text_input(&mut buf.text)
                .w_fill()
                .small()
                .placeholder("Текст ячейки");
            ui.flow().w_fill().gap(4).items_center().children(|ui| {
                ui.text("value_state:").text_size(11).muted();
                for (val, lbl) in [
                    ("present", "present"),
                    ("zero", "0"),
                    ("empty", "\"\""),
                    ("absent", "absent"),
                    ("gap", "gap"),
                    ("", "сброс"),
                ] {
                    let mut b = ui.button(lbl).small();
                    b = if buf.value_state == val {
                        b.primary()
                    } else {
                        b.outline()
                    };
                    if b.clicked() {
                        buf.value_state = val.to_string();
                    }
                }
            });
            if ui
                .button("Сохранить правку")
                .small()
                .primary()
                .disabled(!reviewer_ok)
                .clicked()
            {
                save_req = Some(AmendmentRequest {
                    reviewer: reviewer.clone(),
                    edits: vec![
                        AmendmentEdit {
                            page,
                            block_id: buf.block_id.clone(),
                            field: "cell_text".into(),
                            row: Some(buf.row),
                            col: Some(buf.col),
                            value: Some(buf.text.clone()),
                        },
                        AmendmentEdit {
                            page,
                            block_id: buf.block_id.clone(),
                            field: "cell_state".into(),
                            row: Some(buf.row),
                            col: Some(buf.col),
                            value: non_empty(&buf.value_state),
                        },
                    ],
                });
            }
        });
        if let Some(req) = save_req {
            worker.send(WorkerCmd::SaveAmendments {
                doc_id: doc_id.to_string(),
                req,
            });
        }
        if close {
            state.cell_edit = None;
        }
        return;
    }

    if let Some(buf) = state.block_edit.as_mut() {
        let mut save_req: Option<AmendmentRequest> = None;
        let mut close = false;
        ui.card().w_fill().p(8).gap(6).children(|ui| {
            ui.row().w_fill().items_center().gap(6).children(|ui| {
                ui.text(format_args!("Редактор блока: {}", buf.block_id))
                    .text_size(12)
                    .font_semibold();
                ui.spacer();
                if ui.button("Закрыть").small().ghost().clicked() {
                    close = true;
                }
            });
            ui.textarea(&mut buf.text).w_fill().multiline(3).small();
            ui.flow().w_fill().gap(6).items_center().children(|ui| {
                ui.text_input(&mut buf.role)
                    .w(110)
                    .small()
                    .placeholder("роль");
                ui.text_input(&mut buf.visibility)
                    .w(95)
                    .small()
                    .placeholder("visible");
                ui.text_input(&mut buf.value_state)
                    .w(95)
                    .small()
                    .placeholder("value_state");
                if ui
                    .button("Сохранить правку")
                    .small()
                    .primary()
                    .disabled(!reviewer_ok)
                    .clicked()
                {
                    save_req = Some(AmendmentRequest {
                        reviewer: reviewer.clone(),
                        edits: vec![
                            AmendmentEdit {
                                page,
                                block_id: buf.block_id.clone(),
                                field: "text".into(),
                                row: None,
                                col: None,
                                value: Some(buf.text.clone()),
                            },
                            AmendmentEdit {
                                page,
                                block_id: buf.block_id.clone(),
                                field: "role".into(),
                                row: None,
                                col: None,
                                value: Some(buf.role.clone()),
                            },
                            AmendmentEdit {
                                page,
                                block_id: buf.block_id.clone(),
                                field: "visibility".into(),
                                row: None,
                                col: None,
                                value: Some(buf.visibility.clone()),
                            },
                            AmendmentEdit {
                                page,
                                block_id: buf.block_id.clone(),
                                field: "value_state".into(),
                                row: None,
                                col: None,
                                value: non_empty(&buf.value_state),
                            },
                        ],
                    });
                }
            });
        });
        if let Some(req) = save_req {
            worker.send(WorkerCmd::SaveAmendments {
                doc_id: doc_id.to_string(),
                req,
            });
        }
        if close {
            state.block_edit = None;
        }
    } else {
        ui.card().w_fill().p(8).children(|ui| {
            ui.text("Нажмите на любой блок ниже (или на ячейку таблицы / рамку на странице), чтобы открыть поля редактирования.")
                .text_size(11)
                .muted();
        });
    }
}

fn non_empty(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}
