//! Pluggable OCR wire transport trait and Unix-socket framing implementation.

use super::validate::FRAME;
use crate::*;
use socket2::{Domain, SockAddr, Socket, Type};
use std::io::{Read, Write};
use std::os::fd::OwnedFd;
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::time::{Duration, Instant};
use unidock_core::ocr_plan::validate_channel_path;

pub(super) const MAX_RESPONSE_BYTES: usize = 32 << 20;
pub const DEFAULT_PAGE_TIMEOUT_S: u64 = 42;
const MIN_PAGE_TIMEOUT_S: u64 = 5;
const MAX_PAGE_TIMEOUT_S: u64 = 300;

pub fn parse_page_timeout_s(raw: Option<&str>) -> Result<Duration> {
    let Some(raw) = raw else {
        return Ok(Duration::from_secs(DEFAULT_PAGE_TIMEOUT_S));
    };
    let secs: u64 = raw
        .trim()
        .parse()
        .map_err(|_| anyhow::anyhow!(Error::Configuration))?;
    ensure!(
        (MIN_PAGE_TIMEOUT_S..=MAX_PAGE_TIMEOUT_S).contains(&secs),
        Error::Configuration
    );
    Ok(Duration::from_secs(secs))
}

fn read_page_timeout_from_env() -> Result<Duration> {
    match std::env::var("FS_OCR_PAGE_TIMEOUT_S") {
        Ok(val) => parse_page_timeout_s(Some(&val)),
        Err(std::env::VarError::NotPresent) => parse_page_timeout_s(None),
        Err(_) => anyhow::bail!(Error::Configuration),
    }
}

pub type SendFn<'a> = dyn FnMut(Instant) -> Result<()> + 'a;
pub type GuardedSend<'a> = dyn FnMut(&mut SendFn<'_>) -> Result<()> + 'a;

/// Transport abstraction for exchanging framed OCR page requests and responses.
/// `send_guarded` invokes the actual socket write while the caller holds the policy permit lock.
pub trait OcrTransport {
    fn request_raw(
        &self,
        request: &Value,
        bytes: &[u8],
        send_guarded: &mut GuardedSend<'_>,
    ) -> Result<Vec<u8>>;
}

pub struct UnixOcrTransport {
    pub socket_path: PathBuf,
}

impl UnixOcrTransport {
    pub fn from_env() -> Result<Self> {
        let raw =
            std::env::var("FS_OCR_SOCKET").map_err(|_| anyhow::anyhow!(Error::Configuration))?;
        Ok(Self {
            socket_path: validate_channel_path(&raw)?,
        })
    }
}

// Even a stream of tiny frames must obey one deadline for the whole page.
struct TimedStream {
    socket: UnixStream,
    deadline: Instant,
}

impl TimedStream {
    fn remaining(&self) -> std::io::Result<Duration> {
        let remaining = self.deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(std::io::ErrorKind::TimedOut.into());
        }
        Ok(remaining)
    }
}

impl Read for TimedStream {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        self.socket.set_read_timeout(Some(self.remaining()?))?;
        let n = self.socket.read(buf)?;
        self.remaining()?;
        Ok(n)
    }
}

impl Write for TimedStream {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.socket.set_write_timeout(Some(self.remaining()?))?;
        let n = self.socket.write(buf)?;
        self.remaining()?;
        Ok(n)
    }

    fn flush(&mut self) -> std::io::Result<()> {
        self.socket.flush()
    }
}

fn read_framed_response(mut socket: TimedStream, chunked: bool) -> Result<Vec<u8>> {
    if chunked {
        let mut all = Vec::new();
        loop {
            let mut len = [0u8; 4];
            socket.read_exact(&mut len)?;
            let chunk_len = u32::from_be_bytes(len) as usize;
            if chunk_len == 0 {
                break;
            }
            ensure!(chunk_len <= FRAME, Error::Limit);
            ensure!(all.len() + chunk_len <= MAX_RESPONSE_BYTES, Error::Limit);
            let mut chunk = vec![0; chunk_len];
            socket.read_exact(&mut chunk)?;
            all.extend_from_slice(&chunk);
        }
        ensure!(!all.is_empty(), Error::Limit);
        Ok(all)
    } else {
        let mut len = [0u8; 4];
        socket.read_exact(&mut len)?;
        let len = u32::from_be_bytes(len) as usize;
        ensure!((1..=MAX_RESPONSE_BYTES).contains(&len), Error::Limit);
        let mut buf = vec![0; len];
        socket.read_exact(&mut buf)?;
        Ok(buf)
    }
}

// Keep the control header bounded even for vector drawings. The optional
// v2 operators travel in one authenticated frame under the same permit.
fn request_frames(request: &Value) -> Result<(Vec<u8>, Vec<u8>)> {
    const HEADER_LIMIT: usize = 32768;
    let header = serde_json::to_vec(request)?;
    if header.len() <= HEADER_LIMIT {
        return Ok((header, Vec::new()));
    }
    ensure!(request["wire_version"] == 2, Error::Limit);
    let mut small = request.as_object().context(Error::BadSchema)?.clone();
    let ops = small.remove("operators").context(Error::Limit)?;
    ensure!(ops.is_object(), Error::BadSchema);
    let payload = serde_json::to_vec(&ops)?;
    ensure!(payload.len() <= FRAME, Error::Limit);
    small.insert("operator_bytes".into(), Value::from(payload.len()));
    small.insert("operator_sha".into(), Value::from(hash(&payload)));
    let header = serde_json::to_vec(&small)?;
    ensure!(header.len() <= HEADER_LIMIT, Error::Limit);
    Ok((header, payload))
}

impl OcrTransport for UnixOcrTransport {
    fn request_raw(
        &self,
        request: &Value,
        bytes: &[u8],
        send_guarded: &mut GuardedSend<'_>,
    ) -> Result<Vec<u8>> {
        let started = Instant::now();
        let timeout = read_page_timeout_from_env()?.min(super::read_doc_budget_from_env()?);
        let deadline = started + timeout;
        let (header, operators) = request_frames(request)?;
        let client = Socket::new(Domain::UNIX, Type::STREAM, None)?;
        client.set_nonblocking(true)?;
        client.connect(&SockAddr::unix(&self.socket_path)?)?;
        client.set_nonblocking(false)?;
        let mut stream = TimedStream {
            socket: UnixStream::from(OwnedFd::from(client)),
            deadline: deadline.min(started + Duration::from_secs(3)),
        };
        let mut method = [0; 32];
        stream.read_exact(&mut method)?;
        ensure!(hex::encode(method) == request["method"], "method");
        send_guarded(&mut |expires| {
            stream.deadline = deadline
                .min(expires)
                .min(Instant::now() + Duration::from_secs(3));
            stream.write_all(&(header.len() as u32).to_be_bytes())?;
            stream.write_all(&header)?;
            stream.write_all(&operators)?;
            stream.write_all(bytes)?;
            Ok(())
        })?;
        stream.deadline = deadline;
        read_framed_response(stream, request["chunked"] == true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn large_vector_summary_stays_bound_to_a_small_header() -> Result<()> {
        let ops = serde_json::json!({"channel_a_segments": vec![[1,2,3,4]; 4000]});
        let mut req = serde_json::json!({"wire_version":2, "operators":ops});
        let (head, frame) = request_frames(&req)?;
        let parsed: Value = serde_json::from_slice(&head)?;
        assert!(head.len() <= 32768 && frame.len() > 32768);
        assert!(parsed.get("operators").is_none());
        assert_eq!(parsed["operator_sha"], hash(&frame));
        assert_eq!(parsed["operator_bytes"], frame.len());
        assert_eq!(serde_json::from_slice::<Value>(&frame)?, ops);
        req["wire_version"] = Value::from(1);
        assert!(request_frames(&req).is_err());
        req["wire_version"] = Value::from(2);
        req["operators"]["large"] = Value::from("a".repeat(FRAME));
        assert!(request_frames(&req).is_err());
        Ok(())
    }

    #[test]
    fn slow_handshake_and_blocked_upload_share_an_absolute_deadline() -> Result<()> {
        let (socket, mut peer) = UnixStream::pair()?;
        let drip = std::thread::spawn(move || {
            for _ in 0..32 {
                if peer.write_all(&[0]).is_err() {
                    break;
                }
                std::thread::sleep(Duration::from_millis(15));
            }
        });
        let mut stream = TimedStream {
            socket,
            deadline: Instant::now() + Duration::from_millis(90),
        };
        assert!(stream.read_exact(&mut [0; 32]).is_err());
        drop(stream);
        drip.join().unwrap();
        let (socket, _idle) = UnixStream::pair()?;
        let mut stream = TimedStream {
            socket,
            deadline: Instant::now() + Duration::from_millis(90),
        };
        assert!(stream.write_all(&vec![0; 4 << 20]).is_err());
        assert!(stream.remaining().is_err());
        Ok(())
    }

    #[test]
    fn frame_eof_without_terminator_never_exposes_prefix() -> Result<()> {
        for complete in [true, false] {
            let (mut peer, socket) = UnixStream::pair()?;
            peer.write_all(&[0, 0, 0, 2, b'{', b'}'])?;
            if complete {
                peer.write_all(&[0; 4])?;
            }
            drop(peer);
            let result = read_framed_response(
                TimedStream {
                    socket,
                    deadline: Instant::now() + Duration::from_secs(3),
                },
                true,
            );
            if complete {
                assert_eq!(result?, b"{}");
            } else {
                assert!(result.is_err());
            }
        }
        Ok(())
    }

    #[test]
    fn page_timeout_parser_validates_bounds() {
        assert_eq!(
            parse_page_timeout_s(None).unwrap(),
            Duration::from_secs(DEFAULT_PAGE_TIMEOUT_S)
        );
        assert_eq!(
            parse_page_timeout_s(Some("5")).unwrap(),
            Duration::from_secs(5)
        );
        assert_eq!(
            parse_page_timeout_s(Some("120")).unwrap(),
            Duration::from_secs(120)
        );
        assert_eq!(
            parse_page_timeout_s(Some("300")).unwrap(),
            Duration::from_secs(300)
        );
        for bad in ["0", "4", "301", "abc", "-1", ""] {
            assert_eq!(
                Error::from_anyhow(&parse_page_timeout_s(Some(bad)).unwrap_err()),
                Some(Error::Configuration),
                "{bad}"
            );
        }
    }
}
