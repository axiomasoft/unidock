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
        self.fallback = 0;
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
                "text": String::from_utf16_lossy(&self.units),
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
    cell_hidden: Vec<bool>,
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
            cell_hidden: Vec::new(),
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
                let is_hidden = self.cell_hidden.get(ci).copied().unwrap_or(false);
                let mut cell_obj = json!({"col": ci, "text": text});
                if is_hidden {
                    cell_obj["hidden"] = json!(true);
                }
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
            self.cell_hidden.clear();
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
        } else {
            self.cell_hidden.clear();
        }
        self.row_start = None;
        self.in_table = false;
        line.units.clear();
        line.reset_flags();
        line.start = end;
        Ok(())
    }
}

fn charset_encoding(cs: i32) -> Option<&'static Encoding> {
    match cs {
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
    }
}

fn codepage_encoding(cp: Option<i32>) -> Result<&'static Encoding> {
    match cp {
        Some(1250) => Ok(WINDOWS_1250),
        Some(1251) => Ok(WINDOWS_1251),
        Some(1252) => Ok(WINDOWS_1252),
        Some(1253) => Ok(WINDOWS_1253),
        Some(1254) => Ok(WINDOWS_1254),
        Some(1255) => Ok(WINDOWS_1255),
        Some(1256) => Ok(WINDOWS_1256),
        Some(1257) => Ok(WINDOWS_1257),
        Some(1258) => Ok(WINDOWS_1258),
        _ => bail!(Error::Unsupported),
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
    let mut deff: Option<i32> = None;
    let mut default_encoding: Option<&'static Encoding> = Some(WINDOWS_1252);
    let mut stack: Vec<Group> = vec![];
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
                let leaving_header = g.in_header && !stack.last().is_some_and(|p| p.in_header);
                if (stack.len() == 1 || leaving_header) && !tbl.in_table && tbl.cells.is_empty() {
                    line.flush(&mut parts, i, &stack, g)?;
                }
                line.fallback = 0;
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
                        b'~' => line.push_char('\u{00A0}', g),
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
                    b"colortbl"
                    | b"stylesheet"
                    | b"info"
                    | b"fldinst"
                    | b"listtable"
                    | b"listoverridetable"
                    | b"rsidtbl"
                    | b"revtbl"
                    | b"pgdsctbl"
                    | b"themedata"
                    | b"colorschememapping"
                    | b"datastore"
                    | b"latentstyles"
                    | b"xmlnstbl"
                    | b"mmathPr"
                    | b"generator"
                    | b"pnseclvl" => {
                        g.skip = true;
                    }
                    b"f" if g.fonttbl => cur_font = num,
                    b"fcharset" if g.fonttbl => {
                        if let (Some(f), Some(cs)) = (cur_font, num) {
                            fonts.insert(f, charset_encoding(cs));
                        }
                    }
                    _ if g.skip => {}
                    b"deff" => deff = num,
                    b"f" => {
                        if let Some(enc) = num.and_then(|n| fonts.get(&n)) {
                            g.encoding = *enc;
                        }
                    }
                    b"ansicpg" => {
                        let enc = codepage_encoding(num)?;
                        default_encoding = Some(enc);
                        g.encoding = Some(enc);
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
                            if g.hidden {
                                line.has_hidden = true;
                            } else {
                                line.has_visible = true;
                            }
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
                    b"plain" => {
                        g.hidden = false;
                        g.encoding = deff
                            .and_then(|f| fonts.get(&f).copied())
                            .flatten()
                            .or(default_encoding);
                    }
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
                    b"nestcell" => line.push_char('\t', g),
                    b"nestrow" => line.push_char('\n', g),
                    b"cell" => {
                        tbl.row_start.get_or_insert(line.start);
                        let cell_text = String::from_utf16_lossy(&line.units);
                        let is_hidden = !line.has_visible && line.has_hidden;
                        tbl.cells.push(cell_text);
                        tbl.cell_hidden.push(is_hidden);
                        line.units.clear();
                        line.reset_flags();
                        line.start = i;
                    }
                    b"row" => tbl.flush_row(&mut parts, &mut line, i, &stack, g)?,
                    b"par" | b"line" => {
                        line.fallback = 0;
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
                        line.fallback = 0;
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
mod tests;
