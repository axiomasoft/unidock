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
    hidden: bool,
    in_header: bool,
    uc: usize,
    encoding: Option<&'static Encoding>,
}
struct Paragraph {
    start: usize,
    units: Vec<u16>,
    fallback: usize,
    has_visible: bool,
    has_hidden: bool,
}
impl Paragraph {
    fn push_char(&mut self, ch: char, g: Group) {
        if g.skip {
            return;
        }
        let mut buf = [0u16; 2];
        self.units.extend(ch.encode_utf16(&mut buf).iter().copied());
        if !ch.is_whitespace() {
            if g.hidden {
                self.has_hidden = true;
            } else {
                self.has_visible = true;
            }
        }
    }
    fn reset_flags(&mut self) {
        self.has_visible = false;
        self.has_hidden = false;
    }
    fn byte(&mut self, c: u8, g: Group) -> Result<()> {
        if self.fallback > 0 {
            self.fallback -= 1;
        } else if !g.skip {
            if c < 128 {
                self.push_char(c as char, g);
            } else {
                let enc = g
                    .encoding
                    .ok_or_else(|| anyhow::anyhow!(Error::Unsupported))?;
                for ch in enc
                    .decode_without_bom_handling_and_without_replacement(&[c])
                    .context("encoding")?
                    .chars()
                {
                    self.push_char(ch, g);
                }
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
            let groups = stack
                .iter()
                .map(|sg| sg.start)
                .chain([g.start])
                .collect::<Vec<_>>();
            let mut rec = json!({
                "range": [self.start, end],
                "groups": groups,
                "encoding": enc_name,
                "text": String::from_utf16(&self.units)?,
            });
            if !self.has_visible && self.has_hidden {
                rec["hidden"] = json!(true);
            }
            if g.in_header {
                rec["kind"] = json!("header");
            }
            parts.last_mut().unwrap().add(rec)?;
            self.units.clear();
        }
        self.reset_flags();
        self.start = end;
        Ok(())
    }
}
struct CellDef {
    right_x: i32,
    vmerge: Option<&'static str>,
    hmerge: Option<&'static str>,
}

struct TableState {
    in_table: bool,
    table_seq: usize,
    in_run: bool,
    row_in_table: usize,
    irow: Option<i32>,
    row_start: Option<usize>,
    defs: Vec<CellDef>,
    pending_vmerge: Option<&'static str>,
    pending_hmerge: Option<&'static str>,
    cells: Vec<String>,
}

impl TableState {
    fn new() -> Self {
        Self {
            in_table: false,
            table_seq: 1,
            in_run: false,
            row_in_table: 0,
            irow: None,
            row_start: None,
            defs: Vec::new(),
            pending_vmerge: None,
            pending_hmerge: None,
            cells: Vec::new(),
        }
    }

    fn reset_row_defs(&mut self) {
        self.defs.clear();
        self.pending_vmerge = None;
        self.pending_hmerge = None;
        self.irow = None;
    }

    fn end_run(&mut self) {
        if self.in_run {
            self.table_seq += 1;
            self.in_run = false;
            self.row_in_table = 0;
        }
    }

    fn flush_row(
        &mut self,
        parts: &mut [TextPart],
        line: &mut Paragraph,
        end: usize,
        stack: &[Group],
        g: Group,
    ) -> Result<()> {
        if !self.cells.is_empty() {
            self.in_run = true;
            let enc_name = g.encoding.unwrap_or(WINDOWS_1252).name();
            let mut table_cells = Vec::with_capacity(self.cells.len());
            let joined_text = self.cells.join("\t");
            for (ci, text) in self.cells.drain(..).enumerate() {
                let mut cell_obj = json!({"col": ci, "text": text});
                if let Some(def) = self.defs.get(ci) {
                    cell_obj["right_x"] = json!(def.right_x);
                    if let Some(vm) = def.vmerge {
                        cell_obj["vmerge"] = json!(vm);
                    }
                    if let Some(hm) = def.hmerge {
                        cell_obj["hmerge"] = json!(hm);
                    }
                }
                table_cells.push(cell_obj);
            }
            let start = self.row_start.unwrap_or(line.start);
            let groups = stack
                .iter()
                .map(|sg| sg.start)
                .chain([g.start])
                .collect::<Vec<_>>();
            parts.last_mut().unwrap().add(json!({
                "range": [start, end],
                "groups": groups,
                "encoding": enc_name,
                "kind": "table_row",
                "table_id": self.table_seq,
                "table_row": self.row_in_table,
                "irow": self.irow,
                "text": joined_text,
                "table_cells": table_cells,
            }))?;
            self.row_in_table += 1;
        }
        self.row_start = None;
        self.in_table = false;
        line.units.clear();
        line.reset_flags();
        line.start = end;
        Ok(())
    }
}

pub(super) fn parse(b: &[u8]) -> Result<Vec<TextPart>> {
    let mut parts = vec![TextPart::new("/")];
    let mut g = Group {
        start: 0,
        skip: false,
        fonttbl: false,
        hidden: false,
        in_header: false,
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
        has_visible: false,
        has_hidden: false,
    };
    let mut tbl = TableState::new();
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
                if stack.len() == 1 && !tbl.in_table && tbl.cells.is_empty() {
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
                        b'_' => line.push_char('\u{2011}', g),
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
                        let code = num.context("unicode")? as u16;
                        if let Some(ch) = char::from_u32(code as u32) {
                            line.push_char(ch, g);
                        } else if !g.skip {
                            line.units.push(code);
                        }
                        line.fallback = g.uc;
                    }
                    b"endash" => line.push_char('\u{2013}', g),
                    b"emdash" => line.push_char('\u{2014}', g),
                    b"lquote" => line.push_char('\u{2018}', g),
                    b"rquote" => line.push_char('\u{2019}', g),
                    b"ldblquote" => line.push_char('\u{201C}', g),
                    b"rdblquote" => line.push_char('\u{201D}', g),
                    b"bullet" => line.push_char('\u{2022}', g),
                    b"v" => g.hidden = num != Some(0),
                    b"plain" => g.hidden = false,
                    b"headerr" | b"headerl" | b"headerf" | b"footerr" | b"footerl" | b"footerf" => {
                        g.in_header = true
                    }
                    b"pard" => tbl.in_table = false,
                    b"intbl" => {
                        tbl.in_table = true;
                        tbl.row_start.get_or_insert(line.start);
                    }
                    b"trowd" => tbl.reset_row_defs(),
                    b"irow" => tbl.irow = num,
                    b"clvmgf" => tbl.pending_vmerge = Some("start"),
                    b"clvmrg" => tbl.pending_vmerge = Some("continue"),
                    b"clmgf" => tbl.pending_hmerge = Some("start"),
                    b"clmrg" => tbl.pending_hmerge = Some("continue"),
                    b"cellx" => {
                        if let Some(x) = num {
                            tbl.defs.push(CellDef {
                                right_x: x,
                                vmerge: tbl.pending_vmerge.take(),
                                hmerge: tbl.pending_hmerge.take(),
                            });
                        }
                    }
                    b"tab" => line.byte(b'\t', g)?,
                    b"cell" => {
                        tbl.row_start.get_or_insert(line.start);
                        let cell_text = String::from_utf16(&line.units)?;
                        tbl.cells.push(cell_text);
                        line.units.clear();
                        line.reset_flags();
                        line.start = i;
                    }
                    b"row" => tbl.flush_row(&mut parts, &mut line, i, &stack, g)?,
                    b"par" | b"line" => {
                        if tbl.in_table {
                            line.byte(b'\n', g)?;
                        } else {
                            if !line.units.is_empty() {
                                tbl.end_run();
                            }
                            line.flush(&mut parts, i, &stack, g)?;
                        }
                    }
                    b"page" => {
                        if !tbl.in_table && tbl.cells.is_empty() {
                            line.flush(&mut parts, i, &stack, g)?;
                        }
                        tbl.end_run();
                        ensure!(parts.len() < 1024, Error::Limit);
                        parts.push(TextPart::new("/"))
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

    #[test]
    fn rtf_table_preserves_cells_merges_multiline_and_duplicate_trowd() -> Result<()> {
        let raw = concat!(
            r"{\rtf1\ansi\ansicpg1251 Title\par",
            r"\trowd\irow0\clvmgf\cellx1000\cellx3000",
            r"\pard\intbl A1\par A2\cell\pard\intbl B1\cell",
            r"{\trowd\irow0\clvmgf\cellx1000\cellx3000\row}",
            r"\trowd\irow1\clvmrg\cellx1000\cellx2000\cellx3000",
            r"\pard\intbl \cell\pard\intbl B2\cell\pard\intbl C2\cell",
            r"\trowd\irow1\clvmrg\cellx1000\cellx2000\cellx3000\row",
            r"\pard After\par}",
        );
        let parts = parse(raw.as_bytes())?;
        let recs = &parts[0].records;
        assert_eq!(recs.len(), 4);
        assert_eq!(recs[0]["text"], "Title");
        assert_eq!(recs[1]["kind"], "table_row");
        assert_eq!(recs[1]["table_row"], 0);
        assert_eq!(recs[1]["table_cells"][0]["text"], "A1\nA2");
        assert_eq!(recs[1]["table_cells"][0]["vmerge"], "start");
        assert_eq!(recs[1]["table_cells"][0]["right_x"], 1000);
        assert_eq!(recs[1]["table_cells"][1]["text"], "B1");
        assert_eq!(recs[1]["table_cells"][1]["right_x"], 3000);
        assert_eq!(recs[2]["kind"], "table_row");
        assert_eq!(recs[2]["table_row"], 1);
        assert_eq!(recs[2]["table_cells"][0]["vmerge"], "continue");
        assert_eq!(recs[2]["table_cells"][1]["text"], "B2");
        assert_eq!(recs[2]["table_cells"][2]["text"], "C2");
        assert_eq!(recs[3]["text"], "After");
        Ok(())
    }

    #[test]
    fn rtf_decodes_dashes_hidden_text_and_running_headers() -> Result<()> {
        let raw = concat!(
            r"{\rtf1\ansi\ansicpg1251{\headerr 01-\par}",
            r"{\v Hidden\par}{\v0 Shown\par}",
            r"{\v Hidden2\plain Shown2\par}",
            r"Dash\endash Em\emdash\par}",
        );
        let recs = &parse(raw.as_bytes())?[0].records;
        assert_eq!(recs[0]["kind"], "header");
        assert_eq!(recs[1]["hidden"], true);
        assert!(recs[2].get("hidden").is_none());
        assert!(recs[3].get("hidden").is_none());
        assert_eq!(recs[4]["text"], "Dash\u{2013}Em\u{2014}");
        Ok(())
    }
}
