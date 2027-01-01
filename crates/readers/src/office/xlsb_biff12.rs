//! Low-level BIFF12 (`[MS-XLSB]`) framing, varints, XLWideString, and exact RkNumber decoding.

use anyhow::{Context, Result, bail, ensure};
use unidock_model::Error;

/// Hard preflight limit for a single BIFF12 record payload (4-byte varint allows up to 256 MiB).
pub(crate) const MAX_BIFF12_RECORD_SIZE: usize = 16 << 20;

/// Record identifiers (`[MS-XLSB] §2.3`).
pub(crate) const BRT_ROW_HDR: u16 = 0x0000;
pub(crate) const BRT_CELL_BLANK: u16 = 0x0001;
pub(crate) const BRT_CELL_RK: u16 = 0x0002;
pub(crate) const BRT_CELL_ERROR: u16 = 0x0003;
pub(crate) const BRT_CELL_BOOL: u16 = 0x0004;
pub(crate) const BRT_CELL_REAL: u16 = 0x0005;
pub(crate) const BRT_CELL_ST: u16 = 0x0006;
pub(crate) const BRT_CELL_ISST: u16 = 0x0007;
pub(crate) const BRT_FMLA_STRING: u16 = 0x0008;
pub(crate) const BRT_FMLA_NUM: u16 = 0x0009;
pub(crate) const BRT_FMLA_BOOL: u16 = 0x000A;
pub(crate) const BRT_FMLA_ERROR: u16 = 0x000B;
pub(crate) const BRT_SST_ITEM: u16 = 0x0013;
pub(crate) const BRT_FMT: u16 = 0x002C;
pub(crate) const BRT_XF: u16 = 0x002F;
pub(crate) const BRT_COL_INFO: u16 = 0x003C;
pub(crate) const BRT_CELL_RSTRING: u16 = 0x003E;
pub(crate) const BRT_BEGIN_SHEET_DATA: u16 = 0x0091;
pub(crate) const BRT_END_SHEET_DATA: u16 = 0x0092;
pub(crate) const BRT_WB_PROP: u16 = 0x0099;
pub(crate) const BRT_BUNDLE_SH: u16 = 0x009C;
pub(crate) const BRT_BEGIN_SST: u16 = 0x009F;
pub(crate) const BRT_MERGE_CELL: u16 = 0x00B0;
pub(crate) const BRT_SUP_BOOK_SRC: u16 = 0x0163;
pub(crate) const BRT_EXTERN_SHEET: u16 = 0x016A;
pub(crate) const BRT_BEGIN_CELL_XFS: u16 = 0x0269;
pub(crate) const BRT_END_CELL_XFS: u16 = 0x026A;
/// `[MS-XLSB] §2.4.309` (code 625): safe header registration without loading payload.
pub(crate) const BRT_BIG_NAME: u16 = 0x0271;

#[derive(Debug, Clone, Copy)]
pub(crate) struct RawRecord<'a> {
    pub id: u16,
    pub offset: usize,
    pub end: usize,
    pub len: usize,
    pub body: &'a [u8],
}

pub(crate) struct Biff12Reader<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> Biff12Reader<'a> {
    pub fn new(data: &'a [u8]) -> Self {
        Self { data, pos: 0 }
    }

    pub fn next_record(&mut self) -> Result<Option<RawRecord<'a>>> {
        if self.pos >= self.data.len() {
            return Ok(None);
        }
        let offset = self.pos;
        let b0 = self.data[self.pos];
        self.pos += 1;
        let id = if b0 & 0x80 != 0 {
            let b1 = *self.data.get(self.pos).context(Error::Ambiguous)?;
            self.pos += 1;
            u16::from(b0 & 0x7F) | (u16::from(b1 & 0x7F) << 7)
        } else {
            u16::from(b0)
        };
        let mut size = 0usize;
        let mut found = false;
        for i in 0..4 {
            let b = *self.data.get(self.pos).context(Error::Ambiguous)?;
            self.pos += 1;
            size |= usize::from(b & 0x7F) << (7 * i);
            if b & 0x80 == 0 {
                found = true;
                break;
            }
        }
        ensure!(found, Error::Ambiguous);
        ensure!(size <= MAX_BIFF12_RECORD_SIZE, Error::Limit);
        let end = self.pos.checked_add(size).context(Error::Limit)?;
        ensure!(end <= self.data.len(), Error::Ambiguous);
        // For BrtBigName (§2.4.309, code 625) skip payload without slicing into callers.
        let body = if id == BRT_BIG_NAME {
            &[]
        } else {
            &self.data[self.pos..end]
        };
        self.pos = end;
        Ok(Some(RawRecord {
            id,
            offset,
            end,
            len: size,
            body,
        }))
    }
}

pub(crate) fn read_u32(b: &[u8], off: usize) -> Result<u32> {
    Ok(u32::from_le_bytes(
        b.get(off..off + 4).context(Error::Ambiguous)?.try_into()?,
    ))
}

pub(crate) fn read_f64(b: &[u8], off: usize) -> Result<f64> {
    let v = f64::from_le_bytes(b.get(off..off + 8).context(Error::Ambiguous)?.try_into()?);
    ensure!(v.is_finite(), Error::Ambiguous);
    Ok(v)
}

/// Reads an `XLWideString` (u32 char count + UTF-16LE bytes), returning `(string, next_offset)`.
pub(crate) fn read_xl_wide_string(b: &[u8], off: usize) -> Result<(String, usize)> {
    let cch = read_u32(b, off)? as usize;
    let byte_len = cch.checked_mul(2).context(Error::Limit)?;
    ensure!(byte_len <= MAX_BIFF12_RECORD_SIZE, Error::Limit);
    let start = off.checked_add(4).context(Error::Limit)?;
    let end = start.checked_add(byte_len).context(Error::Ambiguous)?;
    let raw = b.get(start..end).context(Error::Ambiguous)?;
    let mut units = Vec::new();
    units
        .try_reserve_exact(cch)
        .map_err(|_| anyhow::anyhow!(Error::Limit))?;
    for pair in raw.as_chunks::<2>().0 {
        units.push(u16::from_le_bytes([pair[0], pair[1]]));
    }
    let s = String::from_utf16(&units).context(Error::Ambiguous)?;
    Ok((s, end))
}

/// Reads an `XLNullableWideString` (`0xFFFFFFFF` -> `None`).
pub(crate) fn read_xl_nullable_wide_string(
    b: &[u8],
    off: usize,
) -> Result<(Option<String>, usize)> {
    let cch = read_u32(b, off)?;
    if cch == 0xFFFF_FFFF {
        return Ok((None, off + 4));
    }
    let (s, next) = read_xl_wide_string(b, off)?;
    Ok((Some(s), next))
}

/// Decodes a 32-bit `RkNumber` (`[MS-XLSB] §2.5.122`).
/// Returns `(lexeme, is_binary_f64)`.
/// Integer RKs (`fInt=1`) bypass `f64` completely and format exactly in integer arithmetic.
pub(crate) fn decode_rk(rk: u32) -> Result<(String, bool)> {
    let f_x100 = (rk & 1) != 0;
    let f_int = (rk & 2) != 0;
    if f_int {
        let i = (rk as i32) >> 2;
        if f_x100 {
            let sign = if i < 0 { "-" } else { "" };
            let abs = (i as i64).unsigned_abs();
            let whole = abs / 100;
            let frac = abs % 100;
            let s = if frac == 0 {
                format!("{sign}{whole}")
            } else if frac.is_multiple_of(10) {
                format!("{sign}{whole}.{}", frac / 10)
            } else {
                format!("{sign}{whole}.{frac:02}")
            };
            return Ok((s, false));
        }
        return Ok((i.to_string(), false));
    }
    let v = f64::from_bits((u64::from(rk & !3)) << 32);
    let v = if f_x100 { v / 100.0 } else { v };
    ensure!(v.is_finite(), Error::Ambiguous);
    Ok((v.to_string(), true))
}

pub(crate) fn error_code_name(code: u8) -> Result<&'static str> {
    match code {
        0x00 => Ok("#NULL!"),
        0x07 => Ok("#DIV/0!"),
        0x0F => Ok("#VALUE!"),
        0x17 => Ok("#REF!"),
        0x1D => Ok("#NAME?"),
        0x24 => Ok("#NUM!"),
        0x2A => Ok("#N/A"),
        0x2B => Ok("#GETTING_DATA"),
        _ => bail!(Error::Ambiguous),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rk_int_exact_and_f64_tagged() -> Result<()> {
        let (s1, is_f64_1) = decode_rk(((12345i32 << 2) | 2) as u32)?;
        assert_eq!((s1.as_str(), is_f64_1), ("12345", false));
        let (s2, is_f64_2) = decode_rk(((12345i32 << 2) | 3) as u32)?;
        assert_eq!((s2.as_str(), is_f64_2), ("123.45", false));
        let (s3, is_f64_3) = decode_rk(((-50i32 << 2) | 3) as u32)?;
        assert_eq!((s3.as_str(), is_f64_3), ("-0.5", false));
        let rk_dbl = ((1.5f64.to_bits() >> 32) as u32) & !3;
        let (s4, is_f64_4) = decode_rk(rk_dbl)?;
        assert_eq!((s4.as_str(), is_f64_4), ("1.5", true));
        Ok(())
    }

    #[test]
    fn rejects_record_over_16_mib_varint() {
        // Record id 0x05, 4-byte varint encoding 16 MiB + 1 (0x0100_0001).
        let sz: u32 = (16 << 20) + 1;
        let rec = [
            0x05u8,
            ((sz & 0x7F) | 0x80) as u8,
            (((sz >> 7) & 0x7F) | 0x80) as u8,
            (((sz >> 14) & 0x7F) | 0x80) as u8,
            ((sz >> 21) & 0x7F) as u8,
        ];
        let mut r = Biff12Reader::new(&rec);
        assert_eq!(
            Error::from_anyhow(&r.next_record().err().unwrap()),
            Some(Error::Limit)
        );
    }

    #[test]
    fn big_name_skips_payload_safely() -> Result<()> {
        // 0x0271 encoded in 2 bytes: low7 = 0x71 | 0x80 = 0xF1, high7 = 0x04.
        let mut buf = vec![0xF1, 0x04, 0x08];
        buf.extend_from_slice(&[0xAA; 8]);
        let mut r = Biff12Reader::new(&buf);
        let rec = r.next_record()?.unwrap();
        assert_eq!(rec.id, BRT_BIG_NAME);
        assert_eq!(rec.len, 8);
        assert!(rec.body.is_empty());
        assert!(r.next_record()?.is_none());
        Ok(())
    }
}
