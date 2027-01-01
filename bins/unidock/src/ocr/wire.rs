//! Pluggable OCR wire transport trait and Unix-socket framing implementation.

use super::validate::FRAME;
use crate::*;
use std::io::{Read, Write};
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

pub type SendFn<'a> = dyn FnMut() -> Result<()> + 'a;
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
struct ResponseStream {
    socket: UnixStream,
    deadline: Instant,
}

impl Read for ResponseStream {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let remaining = self.deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(std::io::ErrorKind::TimedOut.into());
        }
        self.socket.set_read_timeout(Some(remaining))?;
        self.socket.read(buf)
    }
}

fn read_framed_response(mut socket: ResponseStream, chunked: bool) -> Result<Vec<u8>> {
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

impl OcrTransport for UnixOcrTransport {
    fn request_raw(
        &self,
        request: &Value,
        bytes: &[u8],
        send_guarded: &mut GuardedSend<'_>,
    ) -> Result<Vec<u8>> {
        let started = Instant::now();
        let timeout = read_page_timeout_from_env()?.min(super::read_doc_budget_from_env()?);
        let mut socket = UnixStream::connect(&self.socket_path)?;
        socket.set_write_timeout(Some(Duration::from_secs(3)))?;
        let header = serde_json::to_vec(request)?;
        ensure!(header.len() <= 32768, Error::Limit);
        socket.set_read_timeout(Some(Duration::from_secs(3)))?;
        let mut method = [0; 32];
        socket.read_exact(&mut method)?;
        ensure!(hex::encode(method) == request["method"], "method");
        send_guarded(&mut || {
            socket.write_all(&(header.len() as u32).to_be_bytes())?;
            socket.write_all(&header)?;
            socket.write_all(bytes)?;
            Ok(())
        })?;
        let stream = ResponseStream {
            socket,
            deadline: started + timeout,
        };
        read_framed_response(stream, request["chunked"] == true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
                ResponseStream {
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
