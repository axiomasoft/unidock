//! PDF DoS budgets, bounded stream decompression, and JBIG2 segment prescan.
use super::*;
use flate2::read::{DeflateDecoder, ZlibDecoder};
use std::io::Read;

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

#[derive(Debug, Clone, Default)]
pub(crate) struct Jbig2Audit {
    pub segment_count: usize,
    pub has_symbol_dict: bool,
    pub has_text_region: bool,
    pub has_refinement: bool,
    pub lossy_substitution_risk: bool,
    pub l2_confidence_cap: Option<f64>,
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

fn read_bounded(mut reader: impl Read, cap: usize) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    let take_limit = (cap as u64).saturating_add(1);
    reader
        .by_ref()
        .take(take_limit)
        .read_to_end(&mut out)
        .map_err(|_| anyhow::anyhow!(Error::Ambiguous))?;
    ensure!(out.len() <= cap, Error::Limit);
    Ok(out)
}

fn filter_params<'a>(dict: &Dict<'a>) -> Vec<Dict<'a>> {
    if let Some(dp) = dict
        .get::<Dict<'a>>(b"DecodeParms")
        .or_else(|| dict.get::<Dict<'a>>(b"DP"))
    {
        return vec![dp];
    }
    if let Some(arr) = dict
        .get::<Array<'a>>(b"DecodeParms")
        .or_else(|| dict.get::<Array<'a>>(b"DP"))
    {
        return arr
            .raw_iter()
            .take(FLATE_MAX_CHAIN)
            .map(|item| match item {
                MaybeRef::NotRef(Object::Dict(d)) => d,
                _ => Dict::empty(),
            })
            .collect();
    }
    vec![]
}

fn paeth(a: u8, b: u8, c: u8) -> u8 {
    let p = i32::from(a) + i32::from(b) - i32::from(c);
    let pa = (p - i32::from(a)).abs();
    let pb = (p - i32::from(b)).abs();
    let pc = (p - i32::from(c)).abs();
    if pa <= pb && pa <= pc {
        a
    } else if pb <= pc {
        b
    } else {
        c
    }
}

fn apply_predictor(
    data: Vec<u8>,
    params: Option<&Dict<'_>>,
    budget: &mut DocInflateBudget,
) -> Result<Vec<u8>> {
    let Some(dp) = params else {
        return Ok(data);
    };
    let predictor = dp.get::<i32>(b"Predictor").unwrap_or(1);
    if predictor <= 1 {
        return Ok(data);
    }
    let columns = usize::try_from(dp.get::<i32>(b"Columns").unwrap_or(1).max(1))
        .map_err(|_| anyhow::anyhow!(Error::Limit))?;
    let colors = usize::try_from(dp.get::<i32>(b"Colors").unwrap_or(1).max(1))
        .map_err(|_| anyhow::anyhow!(Error::Limit))?;
    let bpc = usize::try_from(dp.get::<i32>(b"BitsPerComponent").unwrap_or(8).max(1))
        .map_err(|_| anyhow::anyhow!(Error::Limit))?;
    let bpp = (colors.saturating_mul(bpc)).div_ceil(8).max(1);
    let row_bytes = columns
        .saturating_mul(colors)
        .saturating_mul(bpc)
        .div_ceil(8);
    ensure!(
        row_bytes > 0 && row_bytes <= FLATE_MAX_STREAM_BYTES,
        Error::Limit
    );

    if predictor == 2 {
        let mut out = data;
        for row in out.chunks_mut(row_bytes) {
            for i in bpp..row.len() {
                row[i] = row[i].wrapping_add(row[i - bpp]);
            }
        }
        return Ok(out);
    }
    if predictor >= 10 {
        // Charge row scratch allocation against DocInflateBudget BEFORE allocating.
        budget.consume(row_bytes)?;
        let stride = row_bytes.saturating_add(1);
        let mut out = Vec::with_capacity(data.len());
        let mut prev = vec![0u8; row_bytes];
        let mut cur = Vec::new();
        for chunk in data.chunks(stride) {
            if chunk.is_empty() {
                continue;
            }
            let filter_type = chunk[0];
            let src = &chunk[1..];
            cur.clear();
            cur.resize(src.len(), 0);
            for i in 0..src.len() {
                let left = if i >= bpp { cur[i - bpp] } else { 0 };
                let up = prev.get(i).copied().unwrap_or(0);
                let up_left = if i >= bpp {
                    prev.get(i - bpp).copied().unwrap_or(0)
                } else {
                    0
                };
                cur[i] = match filter_type {
                    0 => src[i],
                    1 => src[i].wrapping_add(left),
                    2 => src[i].wrapping_add(up),
                    3 => src[i].wrapping_add(((u16::from(left) + u16::from(up)) / 2) as u8),
                    4 => src[i].wrapping_add(paeth(left, up, up_left)),
                    _ => src[i],
                };
            }
            out.extend_from_slice(&cur);
            std::mem::swap(&mut prev, &mut cur);
        }
        return Ok(out);
    }
    Ok(data)
}

fn inflate_flate(input: &[u8], cap: usize, max_ratio: usize) -> Result<Vec<u8>> {
    let decoded = match read_bounded(ZlibDecoder::new(input), cap) {
        Ok(v) => v,
        Err(e) if Error::from_anyhow(&e) == Some(Error::Limit) => return Err(e),
        Err(_) => read_bounded(DeflateDecoder::new(input), cap)?,
    };
    let baseline = input.len().max(64);
    ensure!(
        decoded.len() <= baseline.saturating_mul(max_ratio),
        Error::Limit
    );
    Ok(decoded)
}

fn decode_ascii_hex(input: &[u8], cap: usize) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut hi: Option<u8> = None;
    for &b in input {
        if b == b'>' {
            break;
        }
        let nib = match b {
            b'0'..=b'9' => b - b'0',
            b'a'..=b'f' => b - b'a' + 10,
            b'A'..=b'F' => b - b'A' + 10,
            b' ' | b'\t' | b'\r' | b'\n' | 0x0C | 0x00 => continue,
            _ => bail!(Error::Ambiguous),
        };
        if let Some(h) = hi.take() {
            ensure!(out.len() < cap, Error::Limit);
            out.push((h << 4) | nib);
        } else {
            hi = Some(nib);
        }
    }
    if let Some(h) = hi {
        ensure!(out.len() < cap, Error::Limit);
        out.push(h << 4);
    }
    Ok(out)
}

fn decode_run_length(input: &[u8], cap: usize) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut i = 0usize;
    while i < input.len() {
        let n = input[i];
        i += 1;
        if n == 128 {
            break;
        } else if n < 128 {
            let count = usize::from(n) + 1;
            ensure!(
                i + count <= input.len() && out.len() + count <= cap,
                Error::Limit
            );
            out.extend_from_slice(&input[i..i + count]);
            i += count;
        } else {
            let count = 257 - usize::from(n);
            ensure!(i < input.len() && out.len() + count <= cap, Error::Limit);
            out.resize(out.len() + count, input[i]);
            i += 1;
        }
    }
    Ok(out)
}

fn decode_ascii85(input: &[u8], cap: usize) -> Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut group = [0u32; 5];
    let mut count = 0usize;
    let mut i = 0usize;
    while i < input.len() {
        let b = input[i];
        i += 1;
        match b {
            b' ' | b'\t' | b'\r' | b'\n' | 0x0C | 0x00 => continue,
            b'~' => {
                if input.get(i) == Some(&b'>') {
                    break;
                }
                bail!(Error::Ambiguous);
            }
            b'z' => {
                ensure!(count == 0 && out.len() + 4 <= cap, Error::Limit);
                out.extend_from_slice(&[0, 0, 0, 0]);
            }
            b'!'..=b'u' => {
                group[count] = u32::from(b - b'!');
                count += 1;
                if count == 5 {
                    let mut acc: u64 = 0;
                    for &d in &group {
                        acc = acc * 85 + u64::from(d);
                    }
                    ensure!(acc <= u64::from(u32::MAX), Error::Ambiguous);
                    ensure!(out.len() + 4 <= cap, Error::Limit);
                    out.extend_from_slice(&(acc as u32).to_be_bytes());
                    count = 0;
                }
            }
            _ => bail!(Error::Ambiguous),
        }
    }
    if count > 0 {
        ensure!(count >= 2, Error::Ambiguous);
        for slot in group.iter_mut().skip(count) {
            *slot = 84;
        }
        let mut acc: u64 = 0;
        for &d in &group {
            acc = acc * 85 + u64::from(d);
        }
        let bytes = (acc.min(u64::from(u32::MAX)) as u32).to_be_bytes();
        let emit = count - 1;
        ensure!(out.len() + emit <= cap, Error::Limit);
        out.extend_from_slice(&bytes[..emit]);
    }
    Ok(out)
}

fn decode_lzw_bounded(input: &[u8], cap: usize, early_change: bool) -> Result<Vec<u8>> {
    struct BitReader<'a> {
        data: &'a [u8],
        bit_pos: usize,
    }
    impl BitReader<'_> {
        fn read(&mut self, bits: usize) -> Option<usize> {
            let mut val = 0usize;
            for _ in 0..bits {
                let byte_idx = self.bit_pos / 8;
                let bit_idx = 7 - (self.bit_pos % 8);
                let byte = *self.data.get(byte_idx)?;
                val = (val << 1) | usize::from((byte >> bit_idx) & 1);
                self.bit_pos += 1;
            }
            Some(val)
        }
    }
    const CLEAR: usize = 256;
    const EOD: usize = 257;
    let mut reader = BitReader {
        data: input,
        bit_pos: 0,
    };
    let mut dict: Vec<Vec<u8>> = (0..=255u8).map(|b| vec![b]).collect();
    dict.push(Vec::new()); // 256
    dict.push(Vec::new()); // 257
    let mut code_size = 9usize;
    let mut prev: Option<Vec<u8>> = None;
    let mut out = Vec::new();
    let ec = usize::from(early_change);

    while let Some(code) = reader.read(code_size) {
        if code == EOD {
            break;
        }
        if code == CLEAR {
            dict.truncate(258);
            code_size = 9;
            prev = None;
            continue;
        }
        let entry = if code < dict.len() {
            dict[code].clone()
        } else if code == dict.len() {
            let mut e = prev
                .clone()
                .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
            e.push(e[0]);
            e
        } else {
            bail!(Error::Ambiguous);
        };
        ensure!(out.len() + entry.len() <= cap, Error::Limit);
        out.extend_from_slice(&entry);
        if let Some(p) = prev
            && dict.len() < 4096
        {
            let mut ne = p;
            ne.push(entry[0]);
            dict.push(ne);
            let threshold = (1usize << code_size) - ec;
            if dict.len() >= threshold && code_size < 12 {
                code_size += 1;
            }
        }
        prev = Some(entry);
    }
    Ok(out)
}

/// Decodes a PDF stream enforcing filter chain depth, per-stream/per-doc size, and expansion ratio caps.
pub(crate) fn decode_stream_bounded(
    stream: &Stream<'_>,
    budget: &mut DocInflateBudget,
    is_1bit: bool,
) -> Result<Vec<u8>> {
    let filters = stream.filters();
    ensure!(filters.len() <= FLATE_MAX_CHAIN, Error::Limit);
    let max_ratio = if is_1bit {
        FLATE_MAX_RATIO_1BIT
    } else {
        FLATE_MAX_RATIO
    };
    let raw = stream.raw_data();
    if filters.is_empty() {
        let cap = FLATE_MAX_STREAM_BYTES.min(budget.remaining());
        ensure!(raw.len() <= cap, Error::Limit);
        budget.consume(raw.len())?;
        return Ok(raw.into_owned());
    }
    let params = filter_params(stream.dict());
    let mut current = raw.into_owned();
    for (idx, filter) in filters.iter().enumerate() {
        let cap = FLATE_MAX_STREAM_BYTES.min(budget.remaining());
        match filter {
            Filter::FlateDecode => {
                let inflated = inflate_flate(&current, cap, max_ratio)?;
                current = apply_predictor(inflated, params.get(idx), budget)?;
            }
            Filter::AsciiHexDecode => {
                current = decode_ascii_hex(&current, cap)?;
            }
            Filter::RunLengthDecode => {
                current = decode_run_length(&current, cap)?;
            }
            Filter::Ascii85Decode => {
                let baseline = current.len().max(64);
                current = decode_ascii85(&current, cap)?;
                ensure!(
                    current.len() <= baseline.saturating_mul(max_ratio),
                    Error::Limit
                );
            }
            Filter::LzwDecode => {
                let baseline = current.len().max(64);
                let early_change = params
                    .get(idx)
                    .and_then(|d| d.get::<i64>(b"EarlyChange"))
                    .map(|v| v != 0)
                    .unwrap_or(true);
                let inflated = decode_lzw_bounded(&current, cap, early_change)?;
                ensure!(
                    inflated.len() <= baseline.saturating_mul(max_ratio),
                    Error::Limit
                );
                current = apply_predictor(inflated, params.get(idx), budget)?;
            }
            _ => bail!(Error::Unsupported),
        }
        ensure!(current.len() <= cap, Error::Limit);
        budget.consume(current.len())?;
    }
    Ok(current)
}

fn scan_jbig2_segments(data: &[u8], audit: &mut Jbig2Audit) -> Result<()> {
    let mut pos = 0usize;
    while pos + 5 <= data.len() {
        // Need 4-byte segment number + 1-byte header flags.
        let flags = data[pos + 4];
        let seg_type = flags & 0x3F;
        let page_assoc_long = (flags & 0x40) != 0;
        let retained_short = (flags & 0x80) == 0;
        let seg_num = u32::from_be_bytes([data[pos], data[pos + 1], data[pos + 2], data[pos + 3]]);
        pos += 5;

        let ref_count: usize;
        if pos >= data.len() {
            break;
        }
        let first_rc = data[pos];
        let rc_prefix = first_rc >> 5;
        if rc_prefix <= 4 {
            ref_count = usize::from(rc_prefix);
            pos += 1;
        } else if rc_prefix == 7 {
            if pos + 4 > data.len() {
                break;
            }
            let raw_rc = u32::from_be_bytes([
                data[pos] & 0x1F,
                data[pos + 1],
                data[pos + 2],
                data[pos + 3],
            ]);
            ref_count = usize::try_from(raw_rc).map_err(|_| anyhow::anyhow!(Error::Limit))?;
            ensure!(ref_count <= JBIG2_MAX_SEGMENTS, Error::Limit);
            let retain_bytes = ref_count.saturating_add(1).div_ceil(8);
            pos = pos.saturating_add(4 + retain_bytes);
        } else {
            // ITU-T T.88 §7.2.4 reserves values 5 and 6 in the 3-bit referred-to count prefix.
            bail!(Error::Ambiguous);
        }
        let ref_size = if seg_num <= 256 {
            1
        } else if seg_num <= 65_536 {
            2
        } else {
            4
        };
        let skip_refs = ref_count.saturating_mul(ref_size);
        let page_assoc_len = if page_assoc_long { 4 } else { 1 };
        if !retained_short {
            // Long form retained count handled above.
        }
        pos = pos.saturating_add(skip_refs + page_assoc_len);
        if pos + 4 > data.len() {
            break;
        }
        let seg_data_len =
            u32::from_be_bytes([data[pos], data[pos + 1], data[pos + 2], data[pos + 3]]);
        pos += 4;

        audit.segment_count += 1;
        ensure!(audit.segment_count <= JBIG2_MAX_SEGMENTS, Error::Limit);
        match seg_type {
            0 => audit.has_symbol_dict = true,
            4 | 6 | 7 => audit.has_text_region = true,
            40 | 42 | 43 => audit.has_refinement = true,
            _ => {}
        }
        if seg_type == 51 {
            // End of file segment.
            break;
        }
        if seg_data_len == u32::MAX {
            // Unknown length (immediate generic region); stop header walk conservatively.
            break;
        }
        let next = pos.saturating_add(seg_data_len as usize);
        if next <= pos || next > data.len() {
            break;
        }
        pos = next;
    }
    Ok(())
}

/// Prescans JBIG2 image dimensions and segment headers before any C++/image decoder runs.
pub(crate) fn prescan_jbig2(
    stream: &Stream<'_>,
    width: u64,
    height: u64,
    globals: Option<&[u8]>,
) -> Result<Jbig2Audit> {
    let pixels = width.saturating_mul(height);
    ensure!(pixels <= JBIG2_MAX_PIXELS, Error::Limit);
    let mut audit = Jbig2Audit::default();
    if let Some(g) = globals {
        scan_jbig2_segments(g, &mut audit)?;
    }
    let raw = stream.raw_data();
    scan_jbig2_segments(&raw, &mut audit)?;
    if audit.has_symbol_dict && (audit.has_text_region || audit.has_refinement) {
        audit.lossy_substitution_risk = true;
        audit.l2_confidence_cap = Some(JBIG2_L2_CONFIDENCE_CAP);
    }
    Ok(audit)
}
