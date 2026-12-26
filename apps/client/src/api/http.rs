//! Pure-stdlib HTTP/1.1 client supporting loopback TCP and Unix domain sockets.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::time::Duration;

const MAX_RESPONSE_BYTES: usize = 64 * 1024 * 1024;
const MAX_HEADER_LINES: usize = 256;
const DEFAULT_TIMEOUT: Duration = Duration::from_secs(30);

/// Fail-closed endpoint restricted strictly to loopback HTTP or a Unix domain socket.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ApiEndpoint {
    LoopbackHttp { host: String, port: u16 },
    UnixSocket(PathBuf),
}

impl ApiEndpoint {
    pub fn parse_loopback_http(raw: &str) -> Result<Self, String> {
        let trimmed = raw.trim().trim_end_matches('/');
        let rest = trimmed
            .strip_prefix("http://")
            .ok_or_else(|| format!("only http:// loopback URLs are allowed: {raw}"))?;
        let authority = rest.split('/').next().unwrap_or(rest);
        let (host, port_str) = if let Some(after) = authority.strip_prefix('[') {
            let (ipv6, tail) = after
                .split_once(']')
                .ok_or_else(|| format!("invalid IPv6 authority: {raw}"))?;
            let port = tail
                .strip_prefix(':')
                .ok_or_else(|| format!("missing port in URL: {raw}"))?;
            (format!("[{ipv6}]"), port)
        } else if let Some((h, p)) = authority.rsplit_once(':') {
            (h.to_string(), p)
        } else {
            (authority.to_string(), "8765")
        };

        let host_lc = host.to_ascii_lowercase();
        if !matches!(host_lc.as_str(), "127.0.0.1" | "localhost" | "[::1]") {
            return Err(format!("non-loopback host rejected (fail-closed): {host}"));
        }
        let port: u16 = port_str
            .parse()
            .map_err(|_| format!("invalid port in URL: {port_str}"))?;
        if port == 0 {
            return Err("port must be > 0".into());
        }
        Ok(Self::LoopbackHttp {
            host: host_lc,
            port,
        })
    }

    pub fn unix_socket(path: PathBuf) -> Result<Self, String> {
        if path.as_os_str().is_empty() {
            return Err("unix socket path must not be empty".into());
        }
        Ok(Self::UnixSocket(path))
    }

    pub fn display_label(&self) -> String {
        match self {
            Self::LoopbackHttp { host, port } => format!("http://{host}:{port}"),
            Self::UnixSocket(path) => format!("unix:{}", path.display()),
        }
    }

    fn host_header(&self) -> String {
        match self {
            Self::LoopbackHttp { host, port } => format!("{host}:{port}"),
            Self::UnixSocket(_) => "localhost".into(),
        }
    }
}

#[derive(Debug, Clone)]
pub struct HttpResponse {
    pub status: u16,
    pub content_type: String,
    pub content_disposition: String,
    pub body: Vec<u8>,
}

impl HttpResponse {
    pub fn is_success(&self) -> bool {
        (200..300).contains(&self.status)
    }

    pub fn error_message(&self) -> String {
        if let Ok(val) = serde_json::from_slice::<serde_json::Value>(&self.body)
            && let Some(msg) = val.get("error").and_then(|v| v.as_str())
        {
            return format!("HTTP {}: {msg}", self.status);
        }
        let text = String::from_utf8_lossy(&self.body);
        let snippet = text.trim();
        if snippet.is_empty() {
            format!("HTTP {}", self.status)
        } else {
            let short: String = snippet.chars().take(180).collect();
            format!("HTTP {}: {short}", self.status)
        }
    }
}

pub fn http_request(
    endpoint: &ApiEndpoint,
    method: &str,
    path_and_query: &str,
    json_body: Option<&[u8]>,
) -> Result<HttpResponse, String> {
    if !path_and_query.starts_with('/') {
        return Err(format!(
            "request path must start with '/': {path_and_query}"
        ));
    }
    let mut head = format!(
        "{method} {path_and_query} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\nAccept: */*\r\n",
        endpoint.host_header()
    );
    if let Some(body) = json_body {
        head.push_str("Content-Type: application/json; charset=utf-8\r\n");
        head.push_str(&format!("Content-Length: {}\r\n", body.len()));
    }
    head.push_str("\r\n");

    match endpoint {
        ApiEndpoint::LoopbackHttp { host, port } => {
            let addr_host = host.trim_start_matches('[').trim_end_matches(']');
            let addr = (addr_host, *port)
                .to_socket_addrs()
                .map_err(|e| format!("resolve {host}:{port}: {e}"))?
                .next()
                .ok_or_else(|| format!("no address for {host}:{port}"))?;
            let stream = TcpStream::connect_timeout(&addr, Duration::from_secs(5))
                .map_err(|e| format!("connect {host}:{port}: {e}"))?;
            let _ = stream.set_read_timeout(Some(DEFAULT_TIMEOUT));
            let _ = stream.set_write_timeout(Some(DEFAULT_TIMEOUT));
            execute_on_stream(stream, head.as_bytes(), json_body)
        }
        ApiEndpoint::UnixSocket(path) => {
            let stream = UnixStream::connect(path)
                .map_err(|e| format!("connect unix:{}: {e}", path.display()))?;
            let _ = stream.set_read_timeout(Some(DEFAULT_TIMEOUT));
            let _ = stream.set_write_timeout(Some(DEFAULT_TIMEOUT));
            execute_on_stream(stream, head.as_bytes(), json_body)
        }
    }
}

fn execute_on_stream<S: Read + Write>(
    mut stream: S,
    head: &[u8],
    body: Option<&[u8]>,
) -> Result<HttpResponse, String> {
    stream
        .write_all(head)
        .map_err(|e| format!("write request headers: {e}"))?;
    if let Some(payload) = body {
        stream
            .write_all(payload)
            .map_err(|e| format!("write request body: {e}"))?;
    }
    stream.flush().map_err(|e| format!("flush request: {e}"))?;

    let mut reader = BufReader::new(stream);
    let mut status_line = String::new();
    reader
        .read_line(&mut status_line)
        .map_err(|e| format!("read status line: {e}"))?;
    let mut parts = status_line.split_whitespace();
    let _proto = parts
        .next()
        .ok_or_else(|| "empty HTTP response status line".to_string())?;
    let status: u16 = parts
        .next()
        .ok_or_else(|| format!("malformed status line: {status_line}"))?
        .parse()
        .map_err(|_| format!("invalid status code: {status_line}"))?;

    let mut headers: HashMap<String, String> = HashMap::new();
    for _ in 0..MAX_HEADER_LINES {
        let mut line = String::new();
        let n = reader
            .read_line(&mut line)
            .map_err(|e| format!("read header: {e}"))?;
        if n == 0 || line == "\r\n" || line == "\n" {
            break;
        }
        if let Some((k, v)) = line.split_once(':') {
            headers.insert(k.trim().to_ascii_lowercase(), v.trim().to_string());
        }
    }

    let content_type = headers.get("content-type").cloned().unwrap_or_default();
    let content_disposition = headers
        .get("content-disposition")
        .cloned()
        .unwrap_or_default();
    let is_chunked = headers
        .get("transfer-encoding")
        .map(|v| v.to_ascii_lowercase().contains("chunked"))
        .unwrap_or(false);

    let body = if is_chunked {
        read_chunked_body(&mut reader)?
    } else if let Some(len_str) = headers.get("content-length") {
        let len: usize = len_str
            .parse()
            .map_err(|_| format!("invalid Content-Length: {len_str}"))?;
        if len > MAX_RESPONSE_BYTES {
            return Err(format!("response exceeds max limit ({len} bytes)"));
        }
        let mut buf = vec![0u8; len];
        reader
            .read_exact(&mut buf)
            .map_err(|e| format!("read fixed body: {e}"))?;
        buf
    } else {
        let mut buf = Vec::new();
        (&mut reader)
            .take((MAX_RESPONSE_BYTES + 1) as u64)
            .read_to_end(&mut buf)
            .map_err(|e| format!("read body: {e}"))?;
        if buf.len() > MAX_RESPONSE_BYTES {
            return Err("response exceeds max limit".into());
        }
        buf
    };

    Ok(HttpResponse {
        status,
        content_type,
        content_disposition,
        body,
    })
}

fn read_chunked_body<R: BufRead>(reader: &mut R) -> Result<Vec<u8>, String> {
    let mut out = Vec::new();
    loop {
        let mut size_line = String::new();
        let n = reader
            .read_line(&mut size_line)
            .map_err(|e| format!("read chunk size: {e}"))?;
        if n == 0 {
            return Err("truncated chunked response".into());
        }
        let hex = size_line.split(';').next().unwrap_or("").trim();
        let size = usize::from_str_radix(hex, 16)
            .map_err(|_| format!("invalid chunk size: {size_line}"))?;
        if size == 0 {
            break;
        }
        if out.len().saturating_add(size) > MAX_RESPONSE_BYTES {
            return Err("chunked response exceeds max limit".into());
        }
        let start = out.len();
        out.resize(start + size, 0);
        reader
            .read_exact(&mut out[start..])
            .map_err(|e| format!("read chunk data: {e}"))?;
        let mut crlf = String::new();
        let _ = reader.read_line(&mut crlf);
    }
    Ok(out)
}

/// Minimal percent-encoder for URL path segments (UTF-8 safe).
pub fn encode_path_segment(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for byte in raw.bytes() {
        if byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_' | b'.' | b'~') {
            out.push(byte as char);
        } else {
            out.push_str(&format!("%{byte:02X}"));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn rejects_non_loopback_hosts() {
        assert!(ApiEndpoint::parse_loopback_http("http://127.0.0.1:8765").is_ok());
        assert!(ApiEndpoint::parse_loopback_http("http://localhost:8765").is_ok());
        assert!(ApiEndpoint::parse_loopback_http("http://[::1]:8765").is_ok());
        assert!(ApiEndpoint::parse_loopback_http("http://0.0.0.0:8765").is_err());
        assert!(ApiEndpoint::parse_loopback_http("https://example.com:443").is_err());
    }

    #[test]
    fn decodes_chunked_body() {
        let mut cursor = Cursor::new(b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n".to_vec());
        let body = read_chunked_body(&mut cursor).unwrap();
        assert_eq!(body, b"hello world");
    }
}
