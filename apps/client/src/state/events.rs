//! Applying asynchronous `WorkerEvent` results onto `AppState`.

use crate::state::{
    AppState, BackgroundWorker, OfficePreviewMode, WorkerCmd, WorkerEvent, is_calamine_spreadsheet,
    is_calamine_spreadsheet_doc, is_libreoffice_renderable,
};
use crate::views::text_preview::is_plain_text_previewable;

impl AppState {
    pub fn apply_event(&mut self, evt: WorkerEvent, worker: &BackgroundWorker) {
        match evt {
            WorkerEvent::ListLoaded(res) => {
                self.list_loading = false;
                match res {
                    Ok(list) => {
                        self.approved_count = list.approved;
                        self.docs = list.documents;
                    }
                    Err(e) => self.set_error(format!("Ошибка загрузки списка: {e}")),
                }
            }
            WorkerEvent::DocLoaded { doc_id, result } => {
                if self.selected_doc_id.as_deref() != Some(doc_id.as_str()) {
                    return;
                }
                self.doc_loading = false;
                match result {
                    Ok(doc) => {
                        let first_page = doc.snapshot.pages.first().map(|p| p.page).unwrap_or(1);
                        if !doc.snapshot.pages.iter().any(|p| p.page == self.page_no) {
                            self.page_no = first_page;
                        }
                        let is_visual = doc.is_visual && doc.has_original;
                        let is_sheet =
                            !is_visual && doc.has_original && is_calamine_spreadsheet_doc(&doc);
                        let is_lo_doc = !is_visual
                            && !is_sheet
                            && doc.has_original
                            && is_libreoffice_renderable(&doc.format);
                        let is_text_doc = !is_visual
                            && !is_sheet
                            && !is_lo_doc
                            && doc.has_original
                            && is_plain_text_previewable(&doc.format);
                        let doc_fmt = if is_calamine_spreadsheet(&doc.format) {
                            doc.format.clone()
                        } else {
                            doc.snapshot
                                .provenance
                                .model
                                .clone()
                                .unwrap_or_else(|| doc.format.clone())
                        };
                        self.active_doc = Some(*doc);
                        self.render_error = None;
                        self.reset_original_preview();
                        self.viewport.reset_fit();
                        self.block_edit = None;
                        self.cell_edit = None;
                        self.page_bitmap = None;
                        self.rotated_bitmap = None;
                        if is_visual {
                            self.render_loading = true;
                            worker.send(WorkerCmd::RenderPage {
                                doc_id,
                                page_no: self.page_no,
                                dpi: self.render_dpi,
                            });
                        } else if is_sheet {
                            self.orig_preview.office_mode = OfficePreviewMode::SpreadsheetGrid;
                            self.orig_preview.workbook_loading = true;
                            worker.send(WorkerCmd::LoadOriginalWorkbook {
                                doc_id,
                                format_ext: doc_fmt,
                            });
                        } else if is_lo_doc {
                            self.orig_preview.office_mode = OfficePreviewMode::LibreOfficePrint;
                            self.orig_preview.print_page_no = 1;
                            self.orig_preview.overlays_loading = true;
                            self.render_loading = true;
                            worker.send(WorkerCmd::LoadPreviewOverlays {
                                doc_id: doc_id.clone(),
                            });
                            worker.send(WorkerCmd::RenderPage {
                                doc_id,
                                page_no: 1,
                                dpi: self.render_dpi,
                            });
                        } else if is_text_doc {
                            self.orig_preview.text_loading = true;
                            self.orig_preview.text_error = None;
                            worker.send(WorkerCmd::LoadOriginalText {
                                doc_id,
                                format_ext: doc_fmt,
                            });
                        }
                    }
                    Err(e) => self.set_error(format!("Ошибка загрузки документа: {e}")),
                }
            }
            WorkerEvent::PageRendered {
                doc_id,
                page_no,
                dpi,
                total_pages,
                result,
            } => {
                let expected_page = if self.is_libreoffice_print_active() {
                    self.orig_preview.print_page_no
                } else {
                    self.page_no
                };
                if self.selected_doc_id.as_deref() != Some(doc_id.as_str())
                    || expected_page != page_no
                    || self.render_dpi != dpi
                {
                    return;
                }
                self.render_loading = false;
                if self.is_libreoffice_print_active() && total_pages.is_some() {
                    self.orig_preview.print_total_pages = total_pages;
                }
                match result {
                    Ok(bitmap) => {
                        self.render_error = None;
                        self.page_bitmap = Some(bitmap);
                        self.rotated_bitmap = None;
                        self.sync_rotated_bitmap();
                        self.viewport.bump();
                    }
                    Err(e) => {
                        self.page_bitmap = None;
                        self.rotated_bitmap = None;
                        self.render_error = Some(e);
                        self.viewport.bump();
                    }
                }
            }
            WorkerEvent::PreviewOverlaysLoaded { doc_id, result } => {
                if self.selected_doc_id.as_deref() != Some(doc_id.as_str()) {
                    return;
                }
                self.orig_preview.overlays_loading = false;
                match result {
                    Ok(ov) => {
                        if ov.total_pages >= 1 {
                            self.orig_preview.print_total_pages = Some(ov.total_pages);
                        }
                        self.orig_preview.print_overlays = Some(ov);
                        self.viewport.bump();
                    }
                    Err(_) => {
                        self.orig_preview.print_overlays = None;
                    }
                }
            }
            WorkerEvent::HiddenRowsLoaded {
                doc_id,
                band_key,
                append,
                result,
            } => {
                if self.selected_doc_id.as_deref() != Some(doc_id.as_str()) {
                    return;
                }
                self.orig_preview.loading_hidden_bands.remove(&band_key);
                match result {
                    Ok(resp) => {
                        if append
                            && let Some(existing) =
                                self.orig_preview.expanded_hidden_bands.get_mut(&band_key)
                        {
                            existing.rows.extend(resp.rows);
                            existing.truncated = resp.truncated;
                            existing.total_rows = resp.total_rows;
                        } else {
                            self.orig_preview
                                .expanded_hidden_bands
                                .insert(band_key.clone(), resp);
                        }
                        self.orig_preview.open_hidden_bands.insert(band_key);
                    }
                    Err(e) => {
                        if !self
                            .orig_preview
                            .expanded_hidden_bands
                            .contains_key(&band_key)
                        {
                            self.orig_preview.open_hidden_bands.remove(&band_key);
                        }
                        self.set_error(format!("Скрытые строки: {e}"));
                    }
                }
            }
            WorkerEvent::OriginalWorkbookLoaded { doc_id, result } => {
                if self.selected_doc_id.as_deref() != Some(doc_id.as_str()) {
                    return;
                }
                self.orig_preview.workbook_loading = false;
                match result {
                    Ok(wb) => {
                        self.orig_preview.workbook_error = None;
                        self.orig_preview.active_sheet = 0;
                        self.orig_preview.sheet_scroll_y = 0.0;
                        self.orig_preview.sheet_col_page = 0;
                        self.orig_preview.workbook = Some(*wb);
                    }
                    Err(e) => {
                        self.orig_preview.workbook = None;
                        self.orig_preview.workbook_error = Some(e);
                    }
                }
            }
            WorkerEvent::OriginalTextLoaded { doc_id, result } => {
                if self.selected_doc_id.as_deref() != Some(doc_id.as_str()) {
                    return;
                }
                self.orig_preview.text_loading = false;
                match result {
                    Ok(pv) => {
                        self.orig_preview.text_error = None;
                        self.orig_preview.text_line_page = 0;
                        self.orig_preview.text_preview = Some(*pv);
                    }
                    Err(e) => {
                        self.orig_preview.text_preview = None;
                        self.orig_preview.text_error = Some(e);
                    }
                }
            }
            WorkerEvent::OriginalOpened { doc_id, result } => {
                self.opening_original = false;
                match result {
                    Ok(path) => self.set_info(format!(
                        "Оригинал {doc_id} открыт во внешнем приложении ({})",
                        path.display()
                    )),
                    Err(e) => self.set_error(format!("Не удалось открыть оригинал: {e}")),
                }
            }
            WorkerEvent::AmendmentsSaved { doc_id, result } => match result {
                Ok(res) => {
                    let msg = format!(
                        "Сохранено правок: {} ({doc_id}) — corpus/snapshots/, SHA256SUMS обновлён",
                        res.count
                    );
                    self.set_info(msg);
                    if self.selected_doc_id.as_deref() == Some(&doc_id) {
                        self.doc_loading = true;
                        worker.send(WorkerCmd::LoadDoc { doc_id });
                    }
                    worker.send(WorkerCmd::LoadList);
                }
                Err(e) => {
                    if self.selected_doc_id.as_deref() == Some(&doc_id) {
                        self.doc_loading = false;
                    }
                    self.set_error(format!("Ошибка сохранения правки: {e}"));
                }
            },
            WorkerEvent::StatusUpdated { doc_id, result } => match result {
                Ok(res) => {
                    let st_ru = match res.status.as_str() {
                        "gold_verified" => "Эталон",
                        "disputed" => "На разборе",
                        _ => "Ждёт проверки",
                    };
                    let msg = format!(
                        "{doc_id}: статус «{st_ru}» (проверил: {}). Изменения сохранены.",
                        res.reviewer
                    );
                    self.set_info(msg);
                    if self.selected_doc_id.as_deref() == Some(&doc_id) {
                        self.doc_loading = true;
                        worker.send(WorkerCmd::LoadDoc { doc_id });
                    }
                    worker.send(WorkerCmd::LoadList);
                    worker.send(WorkerCmd::LoadTraining);
                }
                Err(e) => {
                    if self.selected_doc_id.as_deref() == Some(&doc_id) {
                        self.doc_loading = false;
                    }
                    self.set_error(format!("Ошибка смены статуса: {e}"));
                }
            },
            WorkerEvent::AuditLoaded(res) => match res {
                Ok(summary) => {
                    self.audit_error = None;
                    self.audit = Some(summary);
                }
                Err(e) => {
                    self.audit_error = Some(e.clone());
                    self.set_error(format!("Аудит корпуса: {e}"));
                }
            },
            WorkerEvent::ProvidersLoaded(res) | WorkerEvent::ProvidersUpdated(res) => match res {
                Ok(view) => {
                    self.providers_error = None;
                    self.providers = Some(view);
                    worker.send(WorkerCmd::LoadMatrix);
                }
                Err(e) => {
                    self.providers_error = Some(e.clone());
                    self.set_error(format!("API провайдеров: {e}"));
                }
            },
            WorkerEvent::MatrixLoaded(res) => match res {
                Ok(view) => {
                    self.matrix_error = None;
                    self.matrix = Some(view);
                }
                Err(e) => {
                    self.matrix_error = Some(e.clone());
                    self.set_error(format!("Матрица бенчмарков: {e}"));
                }
            },
            WorkerEvent::TrainingLoaded(res) => match res {
                Ok(view) => {
                    self.training_error = None;
                    self.training = Some(view);
                }
                Err(e) => {
                    self.training_error = Some(e.clone());
                    self.set_error(format!("Обучение: {e}"));
                }
            },
        }
    }
}
