//! PDF DoS budget constants, `DocInflateBudget`, and raw trailer `/Encrypt` detection.

use super::super::*;

pub(crate) const FLATE_MAX_CHAIN: usize = 4;
pub(crate) const FLATE_MAX_STREAM_BYTES: usize = 16 << 20;
pub(crate) const FLATE_MAX_DOC_BYTES: usize = 64 << 20;
#[allow(dead_code)]
pub(crate) const FLATE_MAX_DOC_BYTES_PROD: usize = 256 << 20;
pub(crate) const FLATE_MAX_RATIO: usize = 250;
pub(crate) const FLATE_MAX_RATIO_1BIT: usize = 800;

pub(crate) const JBIG2_MAX_SEGMENTS: usize = 4_096;
pub(crate) const JBIG2_MAX_PIXELS: u64 = 64_000_000;
pub(crate) const JBIG2_L2_CONFIDENCE_CAP: f64 = 0.55;

pub(crate) const XOBJ_MAX_DEPTH: usize = 16;
pub(crate) const XOBJ_MAX_TOTAL_INVOCATIONS: usize = 2_048;

pub(crate) const GSTATE_MAX_DEPTH: usize = 64;
pub(crate) const OC_MAX_DEPTH: usize = 64;
pub(crate) const OPS_MAX_PAGE: usize = 250_000;
#[allow(dead_code)]
pub(crate) const OPS_MAX_CAD: usize = 1_000_000;
#[allow(dead_code)]
pub(crate) const VECTOR_MAX_SEGMENTS: usize = 16_384;
pub(crate) const CHANNEL_A_MAX_SEGMENTS: usize = 50_000;

#[derive(Debug, Clone)]
pub(crate) struct DocInflateBudget {
    remaining: usize,
}

impl DocInflateBudget {
    pub(crate) fn new(limit: usize) -> Self {
        Self { remaining: limit }
    }

    pub(crate) fn remaining(&self) -> usize {
        self.remaining
    }

    pub(crate) fn consume(&mut self, bytes: usize) -> Result<()> {
        ensure!(bytes <= self.remaining, Error::Limit);
        self.remaining -= bytes;
        Ok(())
    }
}

impl Default for DocInflateBudget {
    fn default() -> Self {
        Self::new(FLATE_MAX_DOC_BYTES)
    }
}

fn hex_nibble(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn is_pdf_name_terminator(b: u8) -> bool {
    matches!(
        b,
        0x00 | b'\t'
            | b'\n'
            | 0x0C
            | b'\r'
            | b' '
            | b'('
            | b')'
            | b'<'
            | b'>'
            | b'['
            | b']'
            | b'{'
            | b'}'
            | b'/'
            | b'%'
    )
}

/// Decodes PDF Name objects (`/#XX` hex escapes per ISO 32000-1 §7.3.5) and matches `target`.
fn contains_pdf_name(haystack: &[u8], target: &[u8]) -> bool {
    let mut i = 0usize;
    while i < haystack.len() {
        if haystack[i] != b'/' {
            i += 1;
            continue;
        }
        i += 1;
        let mut matched = 0usize;
        let mut ok = true;
        while i < haystack.len() && !is_pdf_name_terminator(haystack[i]) {
            let decoded = if haystack[i] == b'#'
                && i + 2 < haystack.len()
                && let (Some(hi), Some(lo)) =
                    (hex_nibble(haystack[i + 1]), hex_nibble(haystack[i + 2]))
            {
                i += 3;
                (hi << 4) | lo
            } else {
                let b = haystack[i];
                i += 1;
                b
            };
            if ok {
                if matched < target.len() && decoded == target[matched] {
                    matched += 1;
                } else {
                    ok = false;
                }
            }
        }
        if ok && matched == target.len() {
            return true;
        }
    }
    false
}

/// Fast raw-byte check for an `/Encrypt` key (including `#XX` hex-escaped names) inside a PDF
/// trailer or xref stream dictionary.
pub(crate) fn has_trailer_encrypt(raw: &[u8]) -> bool {
    if let Some(pos) = raw.windows(7).rposition(|w| w == b"trailer")
        && contains_pdf_name(&raw[pos..], b"Encrypt")
    {
        return true;
    }
    let tail = &raw[raw.len().saturating_sub(65_536)..];
    contains_pdf_name(tail, b"XRef") && contains_pdf_name(tail, b"Encrypt")
}
