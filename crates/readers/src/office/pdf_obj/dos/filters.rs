//! Bounded PDF stream filter decoders and predictor reversal.

use super::super::*;
use super::budget::{
    DocInflateBudget, FLATE_MAX_CHAIN, FLATE_MAX_RATIO, FLATE_MAX_RATIO_1BIT,
    FLATE_MAX_STREAM_BYTES,
};
use flate2::read::{DeflateDecoder, ZlibDecoder};
use std::io::Read;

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
    dict.push(Vec::new());
    dict.push(Vec::new());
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
