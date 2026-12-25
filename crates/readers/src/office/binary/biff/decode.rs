use super::*;

pub(super) fn display_text(kind: &str, cache: &Value, width: Option<usize>) -> Option<String> {
    let s = cache["lexeme"].as_str()?;
    match kind {
        "str" | "e" => Some(s.into()),
        "n" if s.bytes().all(|c| c.is_ascii_digit()) => {
            let width = width?;
            Some(format!("{s:0>width$}"))
        }
        _ => None,
    }
}

// Decode RK before applying the XF. A scaled integer and a scaled double
// both use the low bit, but only the former needs sign extension.
// Integer RKs are formatted exactly without going through f64.
pub(super) fn rk_lexeme(b: &[u8]) -> Result<(bool, String)> {
    let n = number(b, 0)? as u32;
    if n & 2 != 0 {
        let i = (n as i32) >> 2;
        if n & 1 != 0 {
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
            return Ok((i != 0, s));
        }
        return Ok((true, i.to_string()));
    }
    let v = f64::from_bits(((n & !3) as u64) << 32);
    let v = if n & 1 != 0 { v / 100.0 } else { v };
    ensure!(v.is_finite(), "non-finite");
    Ok((true, v.to_string()))
}

pub(super) fn value(
    r: &Record<'_>,
    xf: usize,
    fmt: Option<u16>,
    projected: Option<&Data>,
) -> Result<(&'static str, Value)> {
    let b = r.body.get(xf + 2..).context("value")?;
    let absent = json!({"state":"absent"});
    let text = || match projected {
        Some(Data::String(s)) if s.is_empty() => ("str", json!({"state":"empty_string"})),
        Some(Data::String(s)) => ("str", json!({"state":"present","lexeme":s})),
        _ => ("str", absent.clone()),
    };
    let flag = |error: bool, v: u8| -> Result<_> {
        if error {
            let name = match v {
                0 => "#NULL!",
                7 => "#DIV/0!",
                15 => "#VALUE!",
                23 => "#REF!",
                29 => "#NAME?",
                36 => "#NUM!",
                42 => "#N/A",
                43 => "#GETTING_DATA",
                _ => bail!("error code"),
            };
            Ok(("e", json!({"state":"error","lexeme":name})))
        } else {
            ensure!(v <= 1, "boolean");
            Ok(("b", json!({"state":"present","lexeme":v.to_string()})))
        }
    };
    let lexeme = match r.id {
        0xbe | 0x201 => return Ok(("blank", absent)),
        0xfd | 0x204 => return Ok(text()),
        0x205 if b.len() == 2 && b[1] <= 1 => return flag(b[1] == 1, b[0]),
        0xbd | 0x27e => {
            let (_, s) = rk_lexeme(b)?;
            s
        }
        6 if b.get(6..8) == Some(&[255, 255]) => {
            return match b[0] {
                0 => Ok(text()),
                1 | 2 => flag(b[0] == 2, b[2]),
                3 => Ok(("str", json!({"state":"empty_string"}))),
                _ => bail!("formula cache"),
            };
        }
        6 | 0x203 => {
            let n = f64::from_le_bytes(b.get(..8).context("Xnum")?.try_into()?);
            ensure!(n.is_finite(), "non-finite");
            n.to_string()
        }
        _ => bail!("cell type"),
    };
    let date =
        matches!(fmt, Some(14..=22 | 45..=47)) || matches!(projected, Some(Data::DateTime(_)));
    Ok((
        if date { "d" } else { "n" },
        json!({"state":"present","lexeme":lexeme}),
    ))
}

// BIFF8 rgce offsets are relative to the token stream. Ref and Area in a
// FORMULA store coordinates even when the copy-relative flags are set.
// Omit the projection for unknown operators, shared and 3D references.
pub(super) fn local_refs(tokens: &[u8]) -> Option<Vec<Value>> {
    let mut at = 0;
    let mut depth = 0usize;
    let mut refs = vec![];
    while at < tokens.len() {
        let t = &tokens[at..];
        let (size, args) = match t[0] {
            0x44 | 0x25 => {
                let area = t[0] == 0x25;
                let size = if area { 9 } else { 5 };
                let mut endpoints = vec![];
                for i in 0..=usize::from(area) {
                    let y = u16_at(t, 1 + 2 * i).ok()?;
                    let x = u16_at(t, size - 2 * (1 + usize::from(area) - i)).ok()?;
                    if x & 0x3f00 != 0 {
                        return None;
                    }
                    endpoints.push(json!({"cell":address(y.into(),(x&255).into()).ok()?,
                        "relative_row":x&0x8000!=0,"relative_col":x&0x4000!=0}));
                }
                refs.push(json!({"range":[at,at+size],"endpoints":endpoints}));
                (size, 0)
            }
            0x1e => (3, 0),
            0x1f => (9, 0),
            0x03..=0x0e => (1, 2),
            0x12..=0x15 => (1, 1),
            0x19 if t.get(1..4) == Some(&[0x10, 0, 0]) => (4, 1),
            _ => return None,
        };
        t.get(..size)?;
        depth = depth.checked_sub(args)? + 1;
        at += size;
    }
    (depth == 1 && !refs.is_empty()).then_some(refs)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local_reference_boundaries() {
        let area = local_refs(&[0x25, 0, 0, 2, 0, 0, 0x80, 1, 0x40, 0x19, 0x10, 0, 0]).unwrap();
        assert_eq!(
            area[0],
            json!({"range":[0,9],"endpoints":[
                {"cell":"A1","relative_row":true,"relative_col":false},
                {"cell":"B3","relative_row":false,"relative_col":true}
            ]})
        );
        for invalid in [
            &[0x5a, 0, 0, 1, 0, 1, 0][..],
            &[0x44, 1, 0, 1],
            &[0x44, 0, 0, 1, 1],
            &[0x44, 0, 0, 0, 0, 3],
            &[0x44, 0, 0, 0, 0, 0x17, 0, 0],
        ] {
            assert!(local_refs(invalid).is_none());
        }
    }

    #[test]
    fn biff_short_mul_record_is_error_not_panic() {
        let mut raw = vec![];
        // BOF worksheet (0x0809, len 4, vers 0x0600, type 0x0010)
        raw.extend_from_slice(&0x0809u16.to_le_bytes());
        raw.extend_from_slice(&4u16.to_le_bytes());
        raw.extend_from_slice(&0x0600u16.to_le_bytes());
        raw.extend_from_slice(&0x0010u16.to_le_bytes());
        // Truncated MULRK (0x00bd, len 1 < 2)
        raw.extend_from_slice(&0x00bdu16.to_le_bytes());
        raw.extend_from_slice(&1u16.to_le_bytes());
        raw.push(0);
        assert!(Sheet::parse(&raw, 0, &[]).is_err());
    }

    #[test]
    fn rk_integer_scaling_is_exact() {
        let rk_pos = (((12345i32 << 2) | 3) as u32).to_le_bytes();
        assert_eq!(rk_lexeme(&rk_pos).unwrap().1, "123.45");
        let rk_neg = (((-50i32 << 2) | 3) as u32).to_le_bytes();
        assert_eq!(rk_lexeme(&rk_neg).unwrap().1, "-0.5");
        let rk_zero = 3u32.to_le_bytes();
        assert_eq!(rk_lexeme(&rk_zero).unwrap().1, "0");
    }
}

#[cfg(kani)]
mod kani_proofs {
    use super::*;

    #[kani::proof]
    fn verify_rk_lexeme_total_on_4_bytes() {
        let bytes: [u8; 4] = kani::any();
        let _ = rk_lexeme(&bytes);
    }

    #[kani::proof]
    fn verify_local_refs_bounded_no_panic() {
        let len: usize = kani::any();
        kani::assume(len <= 10);
        let mut buf = [0u8; 10];
        for b in &mut buf[..len] {
            *b = kani::any();
        }
        let _ = local_refs(&buf[..len]);
    }
}
