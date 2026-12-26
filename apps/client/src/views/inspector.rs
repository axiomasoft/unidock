//! Right pane of Side-by-Side review: metadata, sign-off, blocks, rowspan/colspan tables, editors.

use cpui::{Color, Ui};

use crate::api::{AmendmentEdit, AmendmentRequest, SnapshotBlock, StatusRequest};
use crate::state::{AppState, BackgroundWorker, WorkerCmd};
use crate::views::table_grid::draw_table_grid;
use crate::views::{pill, status_colors, value_state_colors};

pub fn draw_inspector(ui: &mut Ui<'_>, state: &mut AppState, worker: &BackgroundWorker) {
    let t = ui.theme();
    let Some(doc) = state.active_doc.clone() else {
        ui.column().fill().bg(t.surface).center().children(|ui| {
            ui.text("No document loaded").muted();
        });
        return;
    };

    let snap = &doc.snapshot;
    let discs = snap.provenance.discrepancies.len();
    let reviewer_ok = state.has_reviewer();
    let (sbg, sfg) = status_colors(&snap.status);
    let active_blocks: Vec<SnapshotBlock> = state
        .active_page()
        .map(|p| p.blocks.clone())
        .unwrap_or_default();

    ui.column()
        .fill()
        .bg(t.surface)
        .border(1, t.border)
        .p(8)
        .gap(8)
        .children(|ui| {
            // Document metadata header
            ui.card().w_fill().p(8).gap(4).children(|ui| {
                ui.row().w_fill().items_center().gap(6).children(|ui| {
                    ui.heading(&doc.doc_id).text_size(14);
                    pill(
                        ui,
                        &doc.format.to_uppercase(),
                        Color::hex(0x252A36),
                        Color::hex(0xE2E8F0),
                    );
                    pill(ui, &snap.status, sbg, sfg);
                    if snap.provenance.human_verified {
                        pill(
                            ui,
                            "human_verified",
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
                    "family={} | gen={} | model={} | discrepancies={discs}",
                    snap.family_id,
                    snap.provenance.generator,
                    snap.provenance.model.as_deref().unwrap_or("-"),
                ))
                .text_size(11)
                .muted();
                if let Some(rev) = snap.provenance.reviewer.as_deref() {
                    ui.text(format_args!(
                        "last reviewer={rev} at {}",
                        snap.provenance.reviewed_at.as_deref().unwrap_or("-")
                    ))
                    .text_size(11)
                    .muted();
                }
            });

            // Explicit human review sign-off controls
            ui.card().w_fill().p(8).gap(6).children(|ui| {
                ui.row().w_fill().gap(6).items_center().children(|ui| {
                    ui.text_input(&mut state.review_notes)
                        .w_fill()
                        .small()
                        .placeholder("Review notes (required if approving with discrepancies)");
                });
                ui.row().w_fill().gap(6).items_center().children(|ui| {
                    if discs > 0 {
                        ui.checkbox(
                            &mut state.allow_with_discrepancies,
                            "Allow w/ discrepancies",
                        );
                    }
                    let approve_disabled = !reviewer_ok
                        || (discs > 0
                            && !(state.allow_with_discrepancies
                                && !state.review_notes.trim().is_empty()));
                    if ui
                        .button("Approve (gold_verified)")
                        .small()
                        .primary()
                        .disabled(approve_disabled)
                        .clicked()
                    {
                        worker.send(WorkerCmd::SetStatus {
                            doc_id: doc.doc_id.clone(),
                            req: StatusRequest {
                                status: "gold_verified".into(),
                                reviewer: state.reviewer.trim().into(),
                                notes: non_empty(&state.review_notes),
                                allow_with_discrepancies: Some(state.allow_with_discrepancies),
                            },
                        });
                    }
                    if ui
                        .button("Dispute")
                        .small()
                        .danger()
                        .disabled(!reviewer_ok)
                        .clicked()
                    {
                        worker.send(WorkerCmd::SetStatus {
                            doc_id: doc.doc_id.clone(),
                            req: StatusRequest {
                                status: "disputed".into(),
                                reviewer: state.reviewer.trim().into(),
                                notes: non_empty(&state.review_notes),
                                allow_with_discrepancies: None,
                            },
                        });
                    }
                    if ui
                        .button("Reset silver")
                        .small()
                        .outline()
                        .disabled(!reviewer_ok)
                        .clicked()
                    {
                        worker.send(WorkerCmd::SetStatus {
                            doc_id: doc.doc_id.clone(),
                            req: StatusRequest {
                                status: "silver".into(),
                                reviewer: state.reviewer.trim().into(),
                                notes: non_empty(&state.review_notes),
                                allow_with_discrepancies: None,
                            },
                        });
                    }
                });
                if !reviewer_ok {
                    ui.text("Enter Reviewer name in the top bar to enable edits and sign-off.")
                        .text_size(11)
                        .text_color(Color::hex(0xFBBF24));
                }
            });

            // Inline editor for selected block / cell
            draw_editors(ui, state, worker, &doc.doc_id, reviewer_ok);

            // Structured blocks + tables list
            ui.scroll().fill().children(|ui| {
                ui.column().w_fill().gap(6).children(|ui| {
                    for blk in &active_blocks {
                        let is_sel = state.viewport.selected_block_id.as_deref()
                            == Some(blk.block_id.as_str());
                        let border = if is_sel {
                            Color::hex(0x3B82F6)
                        } else {
                            t.border
                        };
                        let bg = if is_sel {
                            Color::hex(0x1B2638)
                        } else {
                            Color::hex(0x151820)
                        };
                        let (_, resp) = ui
                            .column()
                            .w_fill()
                            .p(6)
                            .gap(4)
                            .rounded(5)
                            .bg(bg)
                            .border(1, border)
                            .children_with_response(|ui| {
                                ui.flow().w_fill().gap(4).items_center().children(|ui| {
                                    ui.text(&blk.block_id).text_size(11).font_semibold();
                                    pill(ui, &blk.role, Color::hex(0x252A36), Color::hex(0xCBD5E1));
                                    if blk.criticality == "critical" {
                                        pill(
                                            ui,
                                            "critical",
                                            Color::hex(0x452A11),
                                            Color::hex(0xFBBF24),
                                        );
                                    }
                                    if blk.visibility != "visible" {
                                        pill(
                                            ui,
                                            &blk.visibility,
                                            Color::hex(0x31234A),
                                            Color::hex(0xC4B5FD),
                                        );
                                    }
                                    if let Some(vs) = blk.value_state.as_deref() {
                                        let (vbg, vfg) = value_state_colors(vs);
                                        pill(ui, vs, vbg, vfg);
                                    }
                                    if let Some(addr) = blk.address_ref.as_deref() {
                                        ui.text(addr).text_size(10).muted();
                                    }
                                });
                                if !blk.text.is_empty() {
                                    ui.text(&blk.text).text_size(12);
                                } else {
                                    ui.text("\"\"").text_size(11).muted();
                                }
                                if let Some(tbl) = blk.table.as_ref() {
                                    draw_table_grid(
                                        ui,
                                        state,
                                        &blk.block_id,
                                        tbl.rows,
                                        tbl.cols,
                                        &tbl.cells,
                                    );
                                }
                            });
                        if resp.clicked() {
                            state.select_block(blk);
                        }
                    }
                });
            });
        });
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
        ui.card().w_fill().p(6).gap(4).children(|ui| {
            ui.row().w_fill().items_center().gap(6).children(|ui| {
                ui.text(format_args!(
                    "Cell Editor: {} r{}c{}",
                    buf.block_id, buf.row, buf.col
                ))
                .text_size(12)
                .font_semibold();
                ui.spacer();
                if ui.button("Close").small().ghost().clicked() {
                    close = true;
                }
            });
            ui.text_input(&mut buf.text)
                .w_fill()
                .small()
                .placeholder("cell text");
            ui.row().w_fill().gap(6).items_center().children(|ui| {
                ui.text("state:").text_size(11).muted();
                ui.text_input(&mut buf.value_state)
                    .w(110)
                    .small()
                    .placeholder("zero/empty/absent/gap");
                if ui
                    .button("Save Cell Amendment")
                    .small()
                    .primary()
                    .disabled(!reviewer_ok)
                    .clicked()
                {
                    let st_val = non_empty(&buf.value_state);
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
                                value: st_val,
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
            state.cell_edit = None;
        }
        return;
    }

    if let Some(buf) = state.block_edit.as_mut() {
        let mut save_req: Option<AmendmentRequest> = None;
        let mut close = false;
        ui.card().w_fill().p(6).gap(4).children(|ui| {
            ui.row().w_fill().items_center().gap(6).children(|ui| {
                ui.text(format_args!("Block Editor: {}", buf.block_id))
                    .text_size(12)
                    .font_semibold();
                ui.spacer();
                if ui.button("Close").small().ghost().clicked() {
                    close = true;
                }
            });
            ui.textarea(&mut buf.text).w_fill().multiline(2).small();
            ui.row().w_fill().gap(6).items_center().children(|ui| {
                ui.text_input(&mut buf.role)
                    .w(100)
                    .small()
                    .placeholder("role");
                ui.text_input(&mut buf.visibility)
                    .w(90)
                    .small()
                    .placeholder("visible");
                ui.text_input(&mut buf.value_state)
                    .w(90)
                    .small()
                    .placeholder("value_state");
                if ui
                    .button("Save Amendment")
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
