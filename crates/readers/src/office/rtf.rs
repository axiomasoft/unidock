use super::*;
use encoding_rs::{
    Encoding, WINDOWS_1250, WINDOWS_1251, WINDOWS_1252, WINDOWS_1253, WINDOWS_1254, WINDOWS_1255,
    WINDOWS_1256, WINDOWS_1257, WINDOWS_1258,
};
use unidock_model::Error;

#[derive(Clone, Copy)]
struct Group {
    start: usize,
    skip: bool,
    fonttbl: bool,
    uc: usize,
    encoding: Option<&'static Encoding>,
}
struct Paragraph {
    start: usize,
    units: Vec<u16>,
    fallback: usize,
}
impl Paragraph {
    fn byte(&mut self, c: u8, g: Group) -> Result<()> {
        if self.fallback > 0 {
            self.fallback -= 1;
        } else if !g.skip {
            if c < 128 {
                self.units.push(c as u16)
            } else {
                let enc = g
                    .encoding
                    .ok_or_else(|| anyhow::anyhow!(Error::Unsupported))?;
                self.units.extend(
                    enc.decode_without_bom_handling_and_without_replacement(&[c])
                        .context("encoding")?
                        .encode_utf16(),
                )
            }
        }
        Ok(())
    }
    fn flush(
        &mut self,
        parts: &mut [TextPart],
        end: usize,
        stack: &[Group],
        g: Group,
    ) -> Result<()> {
        if !self.units.is_empty() {
            let enc_name = g.encoding.unwrap_or(WINDOWS_1252).name();
            parts.last_mut().unwrap().add(json!({"range":[self.start,end],"groups":stack.iter().map(|g|g.start).chain([g.start]).collect::<Vec<_>>(),"encoding":enc_name,"text":String::from_utf16(&self.units)?}))?;
            self.units.clear();
        }
        self.start = end;
        Ok(())
    }
}
pub(super) fn parse(b: &[u8]) -> Result<Vec<TextPart>> {
    let mut parts = vec![TextPart::new("/")];
    let mut g = Group {
        start: 0,
        skip: false,
        fonttbl: false,
        uc: 1,
        encoding: Some(WINDOWS_1252),
    };
    let mut fonts: BTreeMap<i32, Option<&'static Encoding>> = BTreeMap::new();
    let mut cur_font: Option<i32> = None;
    let mut stack = vec![];
    let mut line = Paragraph {
        start: 0,
        units: vec![],
        fallback: 0,
    };
    let mut i = 0;
    while i < b.len() {
        let c = b[i];
        i += 1;
        match c {
            b'{' => {
                ensure!(stack.len() < 64, Error::Limit);
                stack.push(g);
                g.start = i - 1;
            }
            b'}' => {
                if stack.len() == 1 {
                    line.flush(&mut parts, i, &stack, g)?
                }
                g = stack.pop().context("rtf")?;
            }
            b'\n' | b'\r' => {}
            b'\\' => {
                let begin = i;
                let sym = *b.get(i).context("rtf")?;
                if !sym.is_ascii_alphabetic() {
                    i += 1;
                    match sym {
                        b'\'' => {
                            let c = u8::from_str_radix(
                                std::str::from_utf8(b.get(i..i + 2).context("rtf")?)?,
                                16,
                            )?;
                            line.byte(c, g)?;
                            i += 2;
                        }
                        b'*' => g.skip = true,
                        b'\\' | b'{' | b'}' => line.byte(sym, g)?,
                        b'~' => line.byte(160, g)?,
                        _ => {}
                    }
                    continue;
                }
                while b.get(i).is_some_and(u8::is_ascii_alphabetic) {
                    i += 1
                }
                let cmd = &b[begin..i];
                let begin = i;
                if b.get(i) == Some(&b'-') {
                    i += 1
                }
                while b.get(i).is_some_and(u8::is_ascii_digit) {
                    i += 1
                }
                let num = if i == begin {
                    None
                } else {
                    Some(std::str::from_utf8(&b[begin..i])?.parse::<i32>()?)
                };
                if b.get(i) == Some(&b' ') {
                    i += 1
                }
                match cmd {
                    b"bin" => {
                        let n = usize::try_from(num.context("bin")?)?;
                        ensure!(n <= b.len() - i, "bin");
                        i += n;
                        parts.last_mut().unwrap().gap = Some("binary_layer");
                    }
                    b"object" | b"pict" | b"header" | b"footer" | b"footnote" => {
                        parts.last_mut().unwrap().gap = Some("embedded_layer");
                        g.skip = true;
                    }
                    b"fonttbl" => {
                        g.skip = true;
                        g.fonttbl = true;
                        cur_font = None;
                    }
                    b"colortbl" | b"stylesheet" | b"info" | b"fldinst" | b"listtable" => {
                        g.skip = true;
                    }
                    b"f" if g.fonttbl => cur_font = num,
                    b"fcharset" if g.fonttbl => {
                        if let (Some(f), Some(cs)) = (cur_font, num) {
                            let enc = match cs {
                                0 | 1 => Some(WINDOWS_1252),
                                161 => Some(WINDOWS_1253),
                                162 => Some(WINDOWS_1254),
                                163 => Some(WINDOWS_1258),
                                177 => Some(WINDOWS_1255),
                                178 => Some(WINDOWS_1256),
                                186 => Some(WINDOWS_1257),
                                204 => Some(WINDOWS_1251),
                                238 => Some(WINDOWS_1250),
                                _ => None,
                            };
                            fonts.insert(f, enc);
                        }
                    }
                    _ if g.skip => {}
                    b"f" => {
                        if let Some(enc) = num.and_then(|n| fonts.get(&n)) {
                            g.encoding = *enc;
                        }
                    }
                    b"ansicpg" => {
                        g.encoding = match num {
                            Some(1250) => Some(WINDOWS_1250),
                            Some(1251) => Some(WINDOWS_1251),
                            Some(1252) => Some(WINDOWS_1252),
                            Some(1253) => Some(WINDOWS_1253),
                            Some(1254) => Some(WINDOWS_1254),
                            Some(1255) => Some(WINDOWS_1255),
                            Some(1256) => Some(WINDOWS_1256),
                            Some(1257) => Some(WINDOWS_1257),
                            Some(1258) => Some(WINDOWS_1258),
                            _ => bail!(Error::Unsupported),
                        }
                    }
                    b"uc" => {
                        g.uc = usize::try_from(num.context("uc")?)?;
                        ensure!(g.uc <= 32, Error::Limit);
                    }
                    b"u" => {
                        line.units.push(num.context("unicode")? as u16);
                        line.fallback = g.uc;
                    }
                    b"tab" | b"cell" => line.byte(b'\t', g)?,
                    b"par" | b"line" | b"row" | b"page" => {
                        line.flush(&mut parts, i, &stack, g)?;
                        if cmd == b"page" {
                            ensure!(parts.len() < 1024, Error::Limit);
                            parts.push(TextPart::new("/"))
                        }
                    }
                    _ => {}
                }
            }
            _ => {
                ensure!(!stack.is_empty() || c.is_ascii_whitespace(), "rtf");
                line.byte(c, g)?;
            }
        }
    }
    ensure!(stack.is_empty(), "rtf");
    Ok(parts)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rtf_fcharset204_decodes_cyrillic() -> Result<()> {
        let raw =
            br"{\rtf1\ansi\ansicpg1252{\fonttbl{\f1\fcharset204 X;}}\f1 \'d1\'ec\'e5\'f2\'e0\par}";
        let parts = parse(raw)?;
        assert_eq!(parts[0].records[0]["text"], "Смета");
        Ok(())
    }

    #[test]
    fn rtf_multi_charset_fonttbl_and_unknown_charset_fail_closed() -> Result<()> {
        let raw = br"{\rtf1\ansi\ansicpg1251{\fonttbl{\f0\fcharset0 A;}{\f1\fcharset161 G;}{\f2\fcharset238 E;}{\f3\fcharset128 J;}{\f4\fcharset204 C;}}\f4 \'d2\'e5\'f1\'f2\par}";
        let parts = parse(raw)?;
        assert_eq!(parts[0].records[0]["text"], "Тест");
        let bad = br"{\rtf1\ansi\ansicpg1251{\fonttbl{\f3\fcharset128 J;}}\f3 \'81\par}";
        assert_eq!(
            Error::from_anyhow(&parse(bad).err().unwrap()),
            Some(Error::Unsupported)
        );
        Ok(())
    }
}
