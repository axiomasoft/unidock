//! Background worker thread for non-blocking HTTP requests and PNG decoding.

use std::path::PathBuf;
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::thread;

use cpui::{Bitmap, Waker};

use crate::api::{
    AmendmentRequest, AmendmentResponse, ApiClient, ApiEndpoint, AuditSummary, BenchmarkMatrixView,
    BenchmarkRunRequest, HiddenRowsResponse, PreviewOverlays, ProfileUpdateRequest, ProvidersView,
    ReviewDocument, ReviewList, SettingsUpdateRequest, StatusRequest, StatusResponse,
    TrainingStatusView,
};
use crate::original_opener::{open_with_system_viewer, stage_original_file};
use crate::spreadsheet::{OriginalWorkbook, parse_workbook_bytes};
use crate::views::text_preview::{OriginalTextPreview, parse_text_preview_bytes};

#[derive(Debug)]
pub enum WorkerCmd {
    LoadList,
    LoadDoc {
        doc_id: String,
    },
    RenderPage {
        doc_id: String,
        page_no: usize,
        dpi: u16,
    },
    LoadPreviewOverlays {
        doc_id: String,
    },
    LoadHiddenRows {
        doc_id: String,
        band_key: String,
        part: String,
        row_start: usize,
        row_end: usize,
        offset: usize,
        limit: usize,
    },
    LoadOriginalWorkbook {
        doc_id: String,
        format_ext: String,
    },
    LoadOriginalText {
        doc_id: String,
        format_ext: String,
    },
    OpenOriginal {
        doc_id: String,
        fallback_name: String,
        tmp_dir: PathBuf,
    },
    SaveAmendments {
        doc_id: String,
        req: AmendmentRequest,
    },
    SetStatus {
        doc_id: String,
        req: StatusRequest,
    },
    LoadAudit,
    LoadProviders,
    UpdateProfile {
        profile_id: String,
        req: ProfileUpdateRequest,
    },
    UpdateSettings {
        req: SettingsUpdateRequest,
    },
    LoadMatrix,
    RunMatrix {
        req: BenchmarkRunRequest,
    },
    LoadTraining,
}

#[derive(Debug)]
pub enum WorkerEvent {
    ListLoaded(Result<ReviewList, String>),
    DocLoaded {
        doc_id: String,
        result: Result<Box<ReviewDocument>, String>,
    },
    PageRendered {
        doc_id: String,
        page_no: usize,
        dpi: u16,
        total_pages: Option<usize>,
        result: Result<Bitmap, String>,
    },
    PreviewOverlaysLoaded {
        doc_id: String,
        result: Result<PreviewOverlays, String>,
    },
    HiddenRowsLoaded {
        doc_id: String,
        band_key: String,
        append: bool,
        result: Result<HiddenRowsResponse, String>,
    },
    OriginalWorkbookLoaded {
        doc_id: String,
        result: Result<Box<OriginalWorkbook>, String>,
    },
    OriginalTextLoaded {
        doc_id: String,
        result: Result<Box<OriginalTextPreview>, String>,
    },
    OriginalOpened {
        doc_id: String,
        result: Result<PathBuf, String>,
    },
    AmendmentsSaved {
        doc_id: String,
        result: Result<AmendmentResponse, String>,
    },
    StatusUpdated {
        doc_id: String,
        result: Result<StatusResponse, String>,
    },
    AuditLoaded(Result<AuditSummary, String>),
    ProvidersLoaded(Result<ProvidersView, String>),
    ProvidersUpdated(Result<ProvidersView, String>),
    MatrixLoaded(Result<BenchmarkMatrixView, String>),
    TrainingLoaded(Result<TrainingStatusView, String>),
}

pub struct BackgroundWorker {
    tx: Sender<WorkerCmd>,
    rx: Receiver<WorkerEvent>,
    waker: Arc<Mutex<Option<Waker>>>,
}

impl BackgroundWorker {
    pub fn spawn(endpoint: ApiEndpoint) -> Self {
        let (cmd_tx, cmd_rx) = mpsc::channel::<WorkerCmd>();
        let (evt_tx, evt_rx) = mpsc::channel::<WorkerEvent>();
        let waker: Arc<Mutex<Option<Waker>>> = Arc::new(Mutex::new(None));
        let worker_waker = Arc::clone(&waker);
        let client = ApiClient::new(endpoint);

        thread::spawn(move || {
            for cmd in cmd_rx {
                let evt = dispatch(&client, cmd);
                if evt_tx.send(evt).is_err() {
                    break;
                }
                if let Ok(guard) = worker_waker.lock()
                    && let Some(w) = guard.as_ref()
                {
                    w.wake();
                }
            }
        });

        Self {
            tx: cmd_tx,
            rx: evt_rx,
            waker,
        }
    }

    pub fn set_waker(&self, waker: Waker) {
        if let Ok(mut guard) = self.waker.lock() {
            *guard = Some(waker);
        }
    }

    pub fn send(&self, cmd: WorkerCmd) {
        let _ = self.tx.send(cmd);
    }

    pub fn drain(&self) -> Vec<WorkerEvent> {
        let mut out = Vec::new();
        while let Ok(evt) = self.rx.try_recv() {
            out.push(evt);
        }
        out
    }
}

fn dispatch(client: &ApiClient, cmd: WorkerCmd) -> WorkerEvent {
    match cmd {
        WorkerCmd::LoadList => WorkerEvent::ListLoaded(client.list_documents()),
        WorkerCmd::LoadDoc { doc_id } => {
            let result = client.get_document(&doc_id).map(Box::new);
            WorkerEvent::DocLoaded { doc_id, result }
        }
        WorkerCmd::RenderPage {
            doc_id,
            page_no,
            dpi,
        } => {
            let mut total_pages = None;
            let result = client
                .render_page_png_with_meta(&doc_id, page_no, dpi)
                .and_then(|(bytes, pages)| {
                    total_pages = pages;
                    Bitmap::from_png(&bytes).map_err(|e| format!("PNG decode: {e}"))
                });
            WorkerEvent::PageRendered {
                doc_id,
                page_no,
                dpi,
                total_pages,
                result,
            }
        }
        WorkerCmd::LoadPreviewOverlays { doc_id } => {
            let result = client.get_preview_overlays(&doc_id);
            WorkerEvent::PreviewOverlaysLoaded { doc_id, result }
        }
        WorkerCmd::LoadHiddenRows {
            doc_id,
            band_key,
            part,
            row_start,
            row_end,
            offset,
            limit,
        } => {
            let result = client.get_hidden_rows(&doc_id, &part, row_start, row_end, offset, limit);
            WorkerEvent::HiddenRowsLoaded {
                doc_id,
                band_key,
                append: offset > 0,
                result,
            }
        }
        WorkerCmd::LoadOriginalWorkbook { doc_id, format_ext } => {
            let result = client
                .download_original(&doc_id)
                .and_then(|(bytes, _)| parse_workbook_bytes(&bytes, &format_ext).map(Box::new));
            WorkerEvent::OriginalWorkbookLoaded { doc_id, result }
        }
        WorkerCmd::LoadOriginalText { doc_id, format_ext } => {
            let result = client
                .download_original(&doc_id)
                .map(|(bytes, _)| Box::new(parse_text_preview_bytes(&bytes, &format_ext)));
            WorkerEvent::OriginalTextLoaded { doc_id, result }
        }
        WorkerCmd::OpenOriginal {
            doc_id,
            fallback_name,
            tmp_dir,
        } => {
            let result = client
                .download_original(&doc_id)
                .and_then(|(bytes, header_name)| {
                    let fname = header_name.unwrap_or(fallback_name);
                    stage_original_file(&tmp_dir, &fname, &bytes)
                })
                .and_then(|path| {
                    open_with_system_viewer(&path)?;
                    Ok(path)
                });
            WorkerEvent::OriginalOpened { doc_id, result }
        }
        WorkerCmd::SaveAmendments { doc_id, req } => {
            let result = client.apply_amendments(&doc_id, &req);
            WorkerEvent::AmendmentsSaved { doc_id, result }
        }
        WorkerCmd::SetStatus { doc_id, req } => {
            let result = client.set_status(&doc_id, &req);
            WorkerEvent::StatusUpdated { doc_id, result }
        }
        WorkerCmd::LoadAudit => WorkerEvent::AuditLoaded(client.get_audit()),
        WorkerCmd::LoadProviders => WorkerEvent::ProvidersLoaded(client.get_providers()),
        WorkerCmd::UpdateProfile { profile_id, req } => {
            WorkerEvent::ProvidersUpdated(client.update_profile(&profile_id, &req))
        }
        WorkerCmd::UpdateSettings { req } => {
            WorkerEvent::ProvidersUpdated(client.update_settings(&req))
        }
        WorkerCmd::LoadMatrix => WorkerEvent::MatrixLoaded(client.get_benchmark_matrix()),
        WorkerCmd::RunMatrix { req } => {
            WorkerEvent::MatrixLoaded(client.run_benchmark_matrix(&req))
        }
        WorkerCmd::LoadTraining => WorkerEvent::TrainingLoaded(client.get_training_status()),
    }
}
