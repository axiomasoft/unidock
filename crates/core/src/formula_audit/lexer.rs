//! Bounded lexer for Excel & OpenFormula expressions.

use super::ast::CellRef;
use anyhow::{Result, bail, ensure};

const MAX_TOKENS: usize = 4_096;

#[derive(Debug, Clone, PartialEq, Eq)]
pub(super) enum Tok {
    Num(String),
    Str(String),
    Ident(String),
    Cell(CellRef),
    ErrLit(String),
    Op(&'static str),
    LParen,
    RParen,
    Sep,
    Colon,
    Hash,
    Pct,
    Eof,
}

fn parse_col_row(s: &str) -> Option<(bool, u32, bool, u32)> {
    let bytes = s.as_bytes();
    let mut i = 0;
    let abs_col = bytes.get(i) == Some(&b'$');
    if abs_col {
        i += 1;
    }
    let col_start = i;
    while bytes.get(i).is_some_and(u8::is_ascii_alphabetic) {
        i += 1;
    }
    let col_len = i - col_start;
    if !(1..=3).contains(&col_len) {
        return None;
    }
    let abs_row = bytes.get(i) == Some(&b'$');
    if abs_row {
        i += 1;
    }
    let row_start = i;
    while bytes.get(i).is_some_and(u8::is_ascii_digit) {
        i += 1;
    }
    if i != bytes.len() || i == row_start {
        return None;
    }
    let mut col = 0u32;
    for &b in &bytes[col_start..col_start + col_len] {
        col = col * 26 + u32::from(b.to_ascii_uppercase() - b'A' + 1);
    }
    let row: u32 = s[row_start..].parse().ok()?;
    if (1..=16_384).contains(&col) && (1..=1_048_576).contains(&row) {
        Some((abs_col, col, abs_row, row))
    } else {
        None
    }
}

fn split_external_sheet(prefix: &str) -> (Option<String>, Option<String>) {
    let clean = prefix.trim_matches('\'');
    if let Some(rest) = clean.strip_prefix('[')
        && let Some((book, sheet)) = rest.split_once(']')
    {
        return (
            Some(book.to_owned()),
            (!sheet.is_empty()).then(|| sheet.to_owned()),
        );
    }
    (None, (!clean.is_empty()).then(|| clean.to_owned()))
}

fn read_cell_suffix(chars: &[char], i: &mut usize) -> String {
    let start = *i;
    while *i < chars.len() && (chars[*i].is_ascii_alphanumeric() || chars[*i] == '$') {
        *i += 1;
    }
    chars[start..*i].iter().collect()
}

fn make_cell_ref(
    sheet: Option<String>,
    external_book: Option<String>,
    cell_str: &str,
    err_msg: &str,
) -> Result<CellRef> {
    let (abs_col, col, abs_row, row) =
        parse_col_row(cell_str).ok_or_else(|| anyhow::anyhow!("{err_msg}"))?;
    Ok(CellRef {
        sheet,
        external_book,
        col,
        row,
        abs_col,
        abs_row,
        spill: false,
    })
}

fn lex_openformula_ref(chars: &[char], i: &mut usize, out: &mut Vec<Tok>) -> Result<()> {
    let start = *i + 1;
    *i += 1;
    while *i < chars.len() && chars[*i] != ']' {
        *i += 1;
    }
    ensure!(*i < chars.len(), "unclosed OpenFormula ref");
    let inner: String = chars[start..*i].iter().collect();
    *i += 1;
    for (idx, part) in inner.split(':').enumerate() {
        if idx > 0 {
            out.push(Tok::Colon);
        }
        let (sheet_p, cell_p) = part.rsplit_once('.').unwrap_or(("", part));
        let sheet = (!sheet_p.is_empty()).then(|| sheet_p.trim_matches('\'').to_owned());
        out.push(Tok::Cell(make_cell_ref(
            sheet,
            None,
            cell_p,
            &format!("bad OF ref: {part}"),
        )?));
    }
    Ok(())
}

fn lex_string(chars: &[char], i: &mut usize) -> Result<Tok> {
    *i += 1;
    let mut val = String::new();
    let mut closed = false;
    while *i < chars.len() {
        if chars[*i] == '"' {
            if chars.get(*i + 1) == Some(&'"') {
                val.push('"');
                *i += 2;
            } else {
                *i += 1;
                closed = true;
                break;
            }
        } else {
            val.push(chars[*i]);
            *i += 1;
        }
    }
    ensure!(closed, "unterminated string literal");
    Ok(Tok::Str(val))
}

fn lex_quoted_sheet(chars: &[char], i: &mut usize) -> Result<Tok> {
    *i += 1;
    let mut name = String::new();
    while *i < chars.len() {
        if chars[*i] == '\'' {
            if chars.get(*i + 1) == Some(&'\'') {
                name.push('\'');
                *i += 2;
            } else {
                *i += 1;
                break;
            }
        } else {
            name.push(chars[*i]);
            *i += 1;
        }
    }
    ensure!(
        chars.get(*i) == Some(&'!'),
        "expected '!' after quoted sheet"
    );
    *i += 1;
    let cell_str = read_cell_suffix(chars, i);
    let (ext, sheet) = split_external_sheet(&name);
    Ok(Tok::Cell(make_cell_ref(
        sheet,
        ext,
        &cell_str,
        "bad cell ref",
    )?))
}

fn lex_external_ref(chars: &[char], i: &mut usize) -> Result<Tok> {
    let start = *i;
    while *i < chars.len() && chars[*i] != '!' {
        *i += 1;
    }
    ensure!(
        chars.get(*i) == Some(&'!'),
        "expected '!' after external ref"
    );
    let prefix: String = chars[start..*i].iter().collect();
    *i += 1;
    let cell_str = read_cell_suffix(chars, i);
    let (ext, sheet) = split_external_sheet(&prefix);
    Ok(Tok::Cell(make_cell_ref(
        sheet,
        ext,
        &cell_str,
        "bad external ref",
    )?))
}

fn lex_number(chars: &[char], i: &mut usize) -> Tok {
    let start = *i;
    while *i < chars.len() && (chars[*i].is_ascii_digit() || chars[*i] == '.') {
        *i += 1;
    }
    if chars.get(*i).is_some_and(|c| matches!(c, 'e' | 'E')) {
        *i += 1;
        if chars.get(*i).is_some_and(|c| matches!(c, '+' | '-')) {
            *i += 1;
        }
        while *i < chars.len() && chars[*i].is_ascii_digit() {
            *i += 1;
        }
    }
    Tok::Num(chars[start..*i].iter().collect())
}

fn lex_ident_or_cell(chars: &[char], i: &mut usize) -> Result<Tok> {
    let start = *i;
    while *i < chars.len()
        && (chars[*i].is_ascii_alphanumeric() || matches!(chars[*i], '$' | '_' | '.'))
    {
        *i += 1;
    }
    let word: String = chars[start..*i].iter().collect();
    if chars.get(*i) == Some(&'!') {
        *i += 1;
        let cell_str = read_cell_suffix(chars, i);
        let (ext, sheet) = split_external_sheet(&word);
        Ok(Tok::Cell(make_cell_ref(
            sheet,
            ext,
            &cell_str,
            "bad sheet ref",
        )?))
    } else if chars.get(*i) != Some(&'(')
        && let Some((abs_col, col, abs_row, row)) = parse_col_row(&word)
    {
        Ok(Tok::Cell(CellRef {
            sheet: None,
            external_book: None,
            col,
            row,
            abs_col,
            abs_row,
            spill: false,
        }))
    } else {
        Ok(Tok::Ident(word))
    }
}

pub(super) fn tokenize(formula: &str) -> Result<Vec<Tok>> {
    let mut s = formula.trim();
    let is_openformula = if let Some(rest) = s.strip_prefix("of:=") {
        s = rest;
        true
    } else if let Some(rest) = s.strip_prefix("of:") {
        s = rest;
        true
    } else {
        s = s.strip_prefix('=').unwrap_or(s);
        false
    };
    let chars: Vec<char> = s.chars().collect();
    let mut out = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        ensure!(out.len() < MAX_TOKENS, "formula token limit");
        let ch = chars[i];
        if ch.is_whitespace() {
            i += 1;
            continue;
        }
        if is_openformula && ch == '[' {
            lex_openformula_ref(&chars, &mut i, &mut out)?;
            continue;
        }
        match ch {
            '"' => out.push(lex_string(&chars, &mut i)?),
            '\'' => out.push(lex_quoted_sheet(&chars, &mut i)?),
            '(' => {
                out.push(Tok::LParen);
                i += 1;
            }
            ')' => {
                out.push(Tok::RParen);
                i += 1;
            }
            ',' | ';' => {
                out.push(Tok::Sep);
                i += 1;
            }
            ':' => {
                out.push(Tok::Colon);
                i += 1;
            }
            '#' => {
                if out.last().is_some_and(|t| matches!(t, Tok::Cell(_))) {
                    out.push(Tok::Hash);
                    i += 1;
                } else {
                    let start = i;
                    i += 1;
                    while i < chars.len()
                        && (chars[i].is_ascii_alphanumeric() || matches!(chars[i], '/' | '!'))
                    {
                        i += 1;
                    }
                    if chars.get(i) == Some(&'?') {
                        i += 1;
                    }
                    out.push(Tok::ErrLit(chars[start..i].iter().collect()));
                }
            }
            '%' => {
                out.push(Tok::Pct);
                i += 1;
            }
            '+' => {
                out.push(Tok::Op("+"));
                i += 1;
            }
            '-' => {
                out.push(Tok::Op("-"));
                i += 1;
            }
            '*' => {
                out.push(Tok::Op("*"));
                i += 1;
            }
            '/' => {
                out.push(Tok::Op("/"));
                i += 1;
            }
            '^' => {
                out.push(Tok::Op("^"));
                i += 1;
            }
            '&' => {
                out.push(Tok::Op("&"));
                i += 1;
            }
            '=' => {
                out.push(Tok::Op("="));
                i += 1;
            }
            '<' => {
                if chars.get(i + 1) == Some(&'>') {
                    out.push(Tok::Op("<>"));
                    i += 2;
                } else if chars.get(i + 1) == Some(&'=') {
                    out.push(Tok::Op("<="));
                    i += 2;
                } else {
                    out.push(Tok::Op("<"));
                    i += 1;
                }
            }
            '>' => {
                if chars.get(i + 1) == Some(&'=') {
                    out.push(Tok::Op(">="));
                    i += 2;
                } else {
                    out.push(Tok::Op(">"));
                    i += 1;
                }
            }
            '[' => out.push(lex_external_ref(&chars, &mut i)?),
            c if c.is_ascii_digit() || c == '.' => out.push(lex_number(&chars, &mut i)),
            c if c.is_ascii_alphabetic() || c == '$' || c == '_' => {
                out.push(lex_ident_or_cell(&chars, &mut i)?)
            }
            other => bail!("unexpected character in formula: {other:?}"),
        }
    }
    out.push(Tok::Eof);
    Ok(out)
}
