//! Typed client for the neutral `/v1/review/*` and `/v1/control/*` APIs.

pub mod control_types;
pub mod http;
pub mod types;

use serde::Serialize;
use serde::de::DeserializeOwned;

pub use control_types::*;
pub use http::{ApiEndpoint, HttpResponse};
pub use types::*;

use http::{encode_path_segment, http_request};

#[derive(Debug, Clone)]
pub struct ApiClient {
    endpoint: ApiEndpoint,
}

impl ApiClient {
    pub fn new(endpoint: ApiEndpoint) -> Self {
        Self { endpoint }
    }

    pub fn endpoint(&self) -> &ApiEndpoint {
        &self.endpoint
    }

    fn get_json<T: DeserializeOwned>(&self, path: &str) -> Result<T, String> {
        let resp = http_request(&self.endpoint, "GET", path, None)?;
        if !resp.is_success() {
            return Err(resp.error_message());
        }
        serde_json::from_slice(&resp.body).map_err(|e| format!("decode {path}: {e}"))
    }

    fn post_json<B: Serialize, T: DeserializeOwned>(
        &self,
        path: &str,
        payload: &B,
        revision: Option<&str>,
    ) -> Result<T, String> {
        let body = serde_json::to_vec(payload).map_err(|e| format!("encode {path}: {e}"))?;
        let resp =
            http::http_request_if_match(&self.endpoint, "POST", path, Some(&body), revision)?;
        if resp.status == 412 {
            return Err("Снимок изменился. Откройте его заново и проверьте изменения.".into());
        }
        if !resp.is_success() {
            return Err(resp.error_message());
        }
        serde_json::from_slice(&resp.body).map_err(|e| format!("decode {path}: {e}"))
    }

    pub fn list_documents(&self) -> Result<ReviewList, String> {
        self.get_json("/v1/review/documents")
    }

    pub fn get_document(&self, doc_id: &str) -> Result<ReviewDocument, String> {
        let path = format!("/v1/review/documents/{}", encode_path_segment(doc_id));
        let resp = http_request(&self.endpoint, "GET", &path, None)?;
        if !resp.is_success() {
            return Err(resp.error_message());
        }
        let mut doc: ReviewDocument =
            serde_json::from_slice(&resp.body).map_err(|e| format!("decode {path}: {e}"))?;
        if doc.doc_id != doc_id || doc.snapshot.snapshot_id != doc_id {
            return Err("Неверный идентификатор документа.".into());
        }
        doc.revision = resp.etag.unwrap_or_default();
        Ok(doc)
    }

    pub fn get_preview_overlays(&self, doc_id: &str) -> Result<PreviewOverlays, String> {
        let path = format!(
            "/v1/review/documents/{}/overlays",
            encode_path_segment(doc_id)
        );
        self.get_json(&path)
    }

    pub fn get_hidden_rows(
        &self,
        doc_id: &str,
        part: &str,
        row_start: usize,
        row_end: usize,
        offset: usize,
        limit: usize,
    ) -> Result<HiddenRowsResponse, String> {
        let path = format!(
            "/v1/review/documents/{}/hidden-rows?part={}&row_start={row_start}&row_end={row_end}&offset={offset}&limit={limit}",
            encode_path_segment(doc_id),
            encode_path_segment(part),
        );
        self.get_json(&path)
    }

    pub fn render_page_png_with_meta(
        &self,
        doc_id: &str,
        page_no: usize,
        dpi: u16,
    ) -> Result<(Vec<u8>, Option<usize>), String> {
        let path = format!(
            "/v1/review/documents/{}/pages/{page_no}/render?dpi={dpi}",
            encode_path_segment(doc_id)
        );
        let resp = http_request(&self.endpoint, "GET", &path, None)?;
        if !resp.is_success() {
            return Err(resp.error_message());
        }
        Ok((resp.body, resp.render_pages))
    }

    pub fn render_page_png(
        &self,
        doc_id: &str,
        page_no: usize,
        dpi: u16,
    ) -> Result<Vec<u8>, String> {
        let (bytes, _) = self.render_page_png_with_meta(doc_id, page_no, dpi)?;
        Ok(bytes)
    }

    pub fn download_original(&self, doc_id: &str) -> Result<(Vec<u8>, Option<String>), String> {
        let path = format!(
            "/v1/review/documents/{}/original",
            encode_path_segment(doc_id)
        );
        let resp = http_request(&self.endpoint, "GET", &path, None)?;
        if !resp.is_success() {
            return Err(resp.error_message());
        }
        let fname = parse_content_disposition_filename(&resp.content_disposition);
        Ok((resp.body, fname))
    }

    pub fn apply_amendments(
        &self,
        doc_id: &str,
        req: &AmendmentRequest,
    ) -> Result<AmendmentResponse, String> {
        let path = format!(
            "/v1/review/documents/{}/amendments",
            encode_path_segment(doc_id)
        );
        self.post_json(&path, req, Some(&req.revision))
    }

    pub fn set_status(&self, doc_id: &str, req: &StatusRequest) -> Result<StatusResponse, String> {
        let path = format!(
            "/v1/review/documents/{}/status",
            encode_path_segment(doc_id)
        );
        self.post_json(&path, req, Some(&req.revision))
    }

    pub fn get_audit(&self) -> Result<AuditSummary, String> {
        self.get_json("/v1/control/audit")
    }

    pub fn get_providers(&self) -> Result<ProvidersView, String> {
        self.get_json("/v1/control/providers")
    }

    pub fn update_profile(
        &self,
        profile_id: &str,
        req: &ProfileUpdateRequest,
    ) -> Result<ProvidersView, String> {
        let path = format!(
            "/v1/control/providers/profiles/{}",
            encode_path_segment(profile_id)
        );
        self.post_json(&path, req, None)
    }

    pub fn update_settings(&self, req: &SettingsUpdateRequest) -> Result<ProvidersView, String> {
        self.post_json("/v1/control/providers/settings", req, None)
    }

    pub fn get_benchmark_matrix(&self) -> Result<BenchmarkMatrixView, String> {
        self.get_json("/v1/control/benchmarks/matrix")
    }

    pub fn run_benchmark_matrix(
        &self,
        req: &BenchmarkRunRequest,
    ) -> Result<BenchmarkMatrixView, String> {
        self.post_json("/v1/control/benchmarks/matrix/run", req, None)
    }

    pub fn get_training_status(&self) -> Result<TrainingStatusView, String> {
        self.get_json("/v1/control/training/status")
    }
}

fn parse_content_disposition_filename(header: &str) -> Option<String> {
    for part in header.split(';') {
        let trimmed = part.trim();
        if let Some(rest) = trimmed.strip_prefix("filename=") {
            let unquoted = rest.trim().trim_matches('"').trim_matches('\'');
            if !unquoted.is_empty() {
                return Some(unquoted.to_string());
            }
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::os::unix::net::UnixListener;
    use std::thread;

    #[test]
    fn unix_socket_review_list_round_trip() {
        let dir = std::env::current_dir().unwrap().join("target");
        let _ = std::fs::create_dir_all(&dir);
        let sock = dir.join(format!("test-client-{}.sock", std::process::id()));
        let _ = std::fs::remove_file(&sock);

        let listener = UnixListener::bind(&sock).unwrap();
        let handle = thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut buf = [0u8; 1024];
            let _ = stream.read(&mut buf);
            let body = r#"{"schema":"review-list/1","total":1,"approved":0,"documents":[{"doc_id":"DOC-1","group":"common","format":"txt","family_id":"fam_1","status":"silver","human_verified":false,"reviewer":null,"reviewed_at":null,"generator":"native-ir/1","model":"txt","pages":1,"blocks":2,"gaps":0,"discrepancies":0,"source_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}]}"#;
            let resp = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                body.len()
            );
            stream.write_all(resp.as_bytes()).unwrap();
        });

        let client = ApiClient::new(ApiEndpoint::unix_socket(sock.clone()).unwrap());
        let list = client.list_documents().unwrap();
        assert_eq!(list.total, 1);
        assert_eq!(list.approved, 0);
        assert_eq!(list.documents[0].status, "silver");
        handle.join().unwrap();
        let _ = std::fs::remove_file(&sock);
    }

    #[test]
    fn status_uses_the_revision_received_with_the_document() {
        use std::io::{BufRead, BufReader};
        let sock =
            std::path::PathBuf::from(format!("target/test-revision-{}.sock", std::process::id()));
        let _ = std::fs::create_dir_all("target");
        let listener = UnixListener::bind(&sock).unwrap();
        let handle = thread::spawn(move || {
            let tag = format!("\"{}\"", "a".repeat(64));
            for get in [true, false] {
                let (mut stream, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(&stream);
                let mut lines = Vec::new();
                let mut len = 0;
                loop {
                    let mut line = String::new();
                    assert!(reader.read_line(&mut line).unwrap() > 0);
                    if line == "\r\n" {
                        break;
                    }
                    if let Some(raw) = line.strip_prefix("Content-Length: ") {
                        len = raw.trim().parse().unwrap();
                    }
                    lines.push(line);
                }
                let mut body = vec![0; len];
                reader.read_exact(&mut body).unwrap();
                if get {
                    let doc = r#"{"schema":"review-document/1","doc_id":"A","format":"txt","has_original":false,"is_visual":false,
                        "snapshot":{"schema":"reference-snapshot/1","snapshot_id":"A","source_sha":"","family_id":"f","cohort":"validation","status":"silver","provenance":{"generator":"test"},"pages":[]}}"#;
                    write!(
                        stream,
                        "HTTP/1.1 200 OK\r\nETag: {tag}\r\nContent-Length: {}\r\n\r\n{doc}",
                        doc.len()
                    )
                    .unwrap();
                } else {
                    assert!(lines.contains(&format!("If-Match: {tag}\r\n")));
                    let json: serde_json::Value = serde_json::from_slice(&body).unwrap();
                    assert!(json.get("revision").is_none());
                    stream
                        .write_all(b"HTTP/1.1 412 Precondition Failed\r\nContent-Length: 0\r\n\r\n")
                        .unwrap();
                }
            }
        });
        let client = ApiClient::new(ApiEndpoint::unix_socket(sock.clone()).unwrap());
        let doc = client.get_document("A").unwrap();
        let request = StatusRequest {
            revision: doc.revision,
            status: "gold_verified".into(),
            reviewer: "expert".into(),
            review_scope: Some("individual".into()),
            notes: None,
            allow_with_discrepancies: None,
        };
        assert!(
            client
                .set_status("A", &request)
                .unwrap_err()
                .contains("Снимок изменился")
        );
        handle.join().unwrap();
        std::fs::remove_file(sock).unwrap();
    }
}
