//! Inline block and table-cell amendment editor panels for the Review Studio inspector.

use cpui::Ui;

use crate::api::{AmendmentEdit, AmendmentRequest, ReviewDocument};
use crate::state::{AppState, BackgroundWorker};

pub fn draw_editors(
    ui: &mut Ui<'_>,
    state: &mut AppState,
    worker: &BackgroundWorker,
    doc: &ReviewDocument,
) {
    let page = state.page_no;

    if let Some(buf) = state.cell_edit.as_mut() {
        let mut save_req: Option<AmendmentRequest> = None;
        let mut close = false;
        ui.card().w_fill().p(8).gap(6).children(|ui| {
            ui.row().w_fill().items_center().gap(6).children(|ui| {
                ui.text(format_args!(
                    "Редактор ячейки: {} (стр. {}, кол. {})",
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
                ui.text("Состояние:").text_size(11).muted();
                for (val, lbl) in [
                    ("present", "Значение"),
                    ("zero", "0"),
                    ("empty", "Пусто"),
                    ("absent", "Прочерк"),
                    ("gap", "Пропуск"),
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
            if ui.button("Сохранить правку").small().primary().clicked() {
                save_req = Some(AmendmentRequest {
                    revision: doc.revision.clone(),
                    reviewer: String::new(),
                    edits: vec![
                        mk_cell_edit(
                            page,
                            &buf.block_id,
                            "cell_text",
                            buf.row,
                            buf.col,
                            Some(buf.text.clone()),
                        ),
                        mk_cell_edit(
                            page,
                            &buf.block_id,
                            "cell_state",
                            buf.row,
                            buf.col,
                            non_empty(&buf.value_state),
                        ),
                    ],
                });
            }
        });
        if let Some(req) = save_req {
            state.request_amendments(doc.doc_id.clone(), req, worker);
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
                    .placeholder("видимость");
                ui.text_input(&mut buf.value_state)
                    .w(95)
                    .small()
                    .placeholder("состояние");
                if ui.button("Сохранить правку").small().primary().clicked() {
                    save_req = Some(AmendmentRequest {
                        revision: doc.revision.clone(),
                        reviewer: String::new(),
                        edits: vec![
                            mk_block_edit(page, &buf.block_id, "text", Some(buf.text.clone())),
                            mk_block_edit(page, &buf.block_id, "role", Some(buf.role.clone())),
                            mk_block_edit(
                                page,
                                &buf.block_id,
                                "visibility",
                                Some(buf.visibility.clone()),
                            ),
                            mk_block_edit(
                                page,
                                &buf.block_id,
                                "value_state",
                                non_empty(&buf.value_state),
                            ),
                        ],
                    });
                }
            });
        });
        if let Some(req) = save_req {
            state.request_amendments(doc.doc_id.clone(), req, worker);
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

fn mk_block_edit(page: usize, bid: &str, field: &str, value: Option<String>) -> AmendmentEdit {
    AmendmentEdit {
        page,
        block_id: bid.into(),
        field: field.into(),
        row: None,
        col: None,
        value,
    }
}

fn mk_cell_edit(
    page: usize,
    bid: &str,
    field: &str,
    row: usize,
    col: usize,
    value: Option<String>,
) -> AmendmentEdit {
    AmendmentEdit {
        page,
        block_id: bid.into(),
        field: field.into(),
        row: Some(row),
        col: Some(col),
        value,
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
