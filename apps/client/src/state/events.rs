//! Applying asynchronous `WorkerEvent` results onto `AppState`.

use crate::state::{AppState, BackgroundWorker, WorkerCmd, WorkerEvent};

impl AppState {
    pub fn apply_event(&mut self, evt: WorkerEvent, worker: &BackgroundWorker) {
        match evt {
            WorkerEvent::ListLoaded(res) => {
                self.list_loading = false;
                match res {
                    Ok(list) => {
                        self.approved_count = list.approved;
                        self.docs = list.documents;
                        if self.selected_doc_id.is_none()
                            && let Some(first) = self.docs.first()
                        {
                            let id = first.doc_id.clone();
                            self.open_doc(id, worker);
                        }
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
                        self.active_doc = Some(*doc);
                        self.render_error = None;
                        self.viewport.reset_fit();
                        self.block_edit = None;
                        self.cell_edit = None;
                        self.page_bitmap = None;
                        if is_visual {
                            self.render_loading = true;
                            worker.send(WorkerCmd::RenderPage {
                                doc_id,
                                page_no: self.page_no,
                                dpi: self.render_dpi,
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
                result,
            } => {
                if self.selected_doc_id.as_deref() != Some(doc_id.as_str())
                    || self.page_no != page_no
                    || self.render_dpi != dpi
                {
                    return;
                }
                self.render_loading = false;
                match result {
                    Ok(bitmap) => {
                        self.render_error = None;
                        self.page_bitmap = Some(bitmap);
                        self.viewport.bump();
                    }
                    Err(e) => {
                        self.page_bitmap = None;
                        self.render_error = Some(e);
                        self.viewport.bump();
                    }
                }
            }
            WorkerEvent::OriginalOpened { doc_id, result } => {
                self.opening_original = false;
                match result {
                    Ok(path) => self.set_info(format!(
                        "Оригинал {doc_id} открыт через xdg-open ({})",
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
                    self.last_saved_notice = Some(msg.clone());
                    self.set_info(msg);
                    self.doc_loading = true;
                    worker.send(WorkerCmd::LoadDoc { doc_id });
                    worker.send(WorkerCmd::LoadList);
                }
                Err(e) => self.set_error(format!("Ошибка сохранения правки: {e}")),
            },
            WorkerEvent::StatusUpdated { doc_id, result } => match result {
                Ok(res) => {
                    let st_ru = match res.status.as_str() {
                        "gold_verified" => "GOLD (эталон)",
                        "disputed" => "СПОРНЫЙ",
                        _ => "SILVER",
                    };
                    let msg = format!(
                        "{doc_id} -> {st_ru} ({}). Сохранено в corpus/snapshots/, SHA256SUMS обновлён",
                        res.reviewer
                    );
                    self.last_saved_notice = Some(msg.clone());
                    self.set_info(msg);
                    self.doc_loading = true;
                    worker.send(WorkerCmd::LoadDoc { doc_id });
                    worker.send(WorkerCmd::LoadList);
                    worker.send(WorkerCmd::LoadTraining);
                }
                Err(e) => self.set_error(format!("Ошибка смены статуса: {e}")),
            },
            WorkerEvent::AuditLoaded(res) => match res {
                Ok(summary) => {
                    self.audit_error = None;
                    self.audit = Some(summary);
                }
                Err(e) => self.audit_error = Some(e),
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
                Err(e) => self.matrix_error = Some(e),
            },
            WorkerEvent::TrainingLoaded(res) => match res {
                Ok(view) => {
                    self.training_error = None;
                    self.training = Some(view);
                }
                Err(e) => self.training_error = Some(e),
            },
        }
    }
}
