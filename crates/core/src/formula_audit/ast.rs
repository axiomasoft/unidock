//! Bounded recursive-descent lexer/parser for Excel & OpenFormula expressions.

use anyhow::{Result, bail, ensure};

const MAX_TOKENS: usize = 4_096;
const MAX_DEPTH: usize = 64;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CellRef {
    pub sheet: Option<String>,
    pub external_book: Option<String>,
    pub col: u32,
    pub row: u32,
    pub abs_col: bool,
    pub abs_row: bool,
    pub spill: bool,
}

impl CellRef {
    pub fn a1(&self) -> String {
        format!(
            "{}{}",
            unidock_model::column(self.col).unwrap_or_default(),
            self.row
        )
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BinOp {
    Add,
    Sub,
    Mul,
    Div,
    Pow,
    Concat,
    Eq,
    Ne,
    Lt,
    Le,
    Gt,
    Ge,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UnOp {
    Plus,
    Neg,
    Percent,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Expr {
    Number(String),
    Text(String),
    Bool(bool),
    Error(String),
    Ref(CellRef),
    Range(CellRef, CellRef),
    Unary(UnOp, Box<Expr>),
    Binary(BinOp, Box<Expr>, Box<Expr>),
    Call(String, Vec<Expr>),
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum Tok {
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

fn tokenize(formula: &str) -> Result<Vec<Tok>> {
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
        // OpenFormula bracketed references: `[.A1]` or `[.A1:.B5]` or `[Sheet1.A1:.B5]`
        if is_openformula && ch == '[' {
            let start = i + 1;
            i += 1;
            while i < chars.len() && chars[i] != ']' {
                i += 1;
            }
            ensure!(i < chars.len(), "unclosed OpenFormula ref");
            let inner: String = chars[start..i].iter().collect();
            i += 1;
            let parts: Vec<&str> = inner.split(':').collect();
            for (idx, part) in parts.iter().enumerate() {
                if idx > 0 {
                    out.push(Tok::Colon);
                }
                let (sheet_p, cell_p) = part.rsplit_once('.').unwrap_or(("", part));
                let (ext, sheet) = if sheet_p.is_empty() {
                    (None, None)
                } else {
                    (None, Some(sheet_p.trim_matches('\'').to_owned()))
                };
                let (abs_col, col, abs_row, row) =
                    parse_col_row(cell_p).ok_or_else(|| anyhow::anyhow!("bad OF ref: {part}"))?;
                out.push(Tok::Cell(CellRef {
                    sheet,
                    external_book: ext,
                    col,
                    row,
                    abs_col,
                    abs_row,
                    spill: false,
                }));
            }
            continue;
        }
        match ch {
            '"' => {
                i += 1;
                let mut val = String::new();
                let mut closed = false;
                while i < chars.len() {
                    if chars[i] == '"' {
                        if chars.get(i + 1) == Some(&'"') {
                            val.push('"');
                            i += 2;
                        } else {
                            i += 1;
                            closed = true;
                            break;
                        }
                    } else {
                        val.push(chars[i]);
                        i += 1;
                    }
                }
                ensure!(closed, "unterminated string literal");
                out.push(Tok::Str(val));
            }
            '\'' => {
                i += 1;
                let mut name = String::new();
                while i < chars.len() {
                    if chars[i] == '\'' {
                        if chars.get(i + 1) == Some(&'\'') {
                            name.push('\'');
                            i += 2;
                        } else {
                            i += 1;
                            break;
                        }
                    } else {
                        name.push(chars[i]);
                        i += 1;
                    }
                }
                ensure!(
                    chars.get(i) == Some(&'!'),
                    "expected '!' after quoted sheet"
                );
                i += 1;
                let cell_start = i;
                while i < chars.len() && (chars[i].is_ascii_alphanumeric() || chars[i] == '$') {
                    i += 1;
                }
                let cell_str: String = chars[cell_start..i].iter().collect();
                let (ext, sheet) = split_external_sheet(&name);
                let (abs_col, col, abs_row, row) =
                    parse_col_row(&cell_str).ok_or_else(|| anyhow::anyhow!("bad cell ref"))?;
                out.push(Tok::Cell(CellRef {
                    sheet,
                    external_book: ext,
                    col,
                    row,
                    abs_col,
                    abs_row,
                    spill: false,
                }));
            }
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
                    let lit: String = chars[start..i].iter().collect();
                    out.push(Tok::ErrLit(lit));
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
            '[' => {
                // Unquoted external workbook reference: `[1]Sheet!A1`
                let start = i;
                while i < chars.len() && chars[i] != '!' {
                    i += 1;
                }
                ensure!(
                    chars.get(i) == Some(&'!'),
                    "expected '!' after external ref"
                );
                let prefix: String = chars[start..i].iter().collect();
                i += 1;
                let cell_start = i;
                while i < chars.len() && (chars[i].is_ascii_alphanumeric() || chars[i] == '$') {
                    i += 1;
                }
                let cell_str: String = chars[cell_start..i].iter().collect();
                let (ext, sheet) = split_external_sheet(&prefix);
                let (abs_col, col, abs_row, row) =
                    parse_col_row(&cell_str).ok_or_else(|| anyhow::anyhow!("bad external ref"))?;
                out.push(Tok::Cell(CellRef {
                    sheet,
                    external_book: ext,
                    col,
                    row,
                    abs_col,
                    abs_row,
                    spill: false,
                }));
            }
            c if c.is_ascii_digit() || c == '.' => {
                let start = i;
                while i < chars.len() && (chars[i].is_ascii_digit() || chars[i] == '.') {
                    i += 1;
                }
                if chars.get(i).is_some_and(|c| matches!(c, 'e' | 'E')) {
                    i += 1;
                    if chars.get(i).is_some_and(|c| matches!(c, '+' | '-')) {
                        i += 1;
                    }
                    while i < chars.len() && chars[i].is_ascii_digit() {
                        i += 1;
                    }
                }
                out.push(Tok::Num(chars[start..i].iter().collect()));
            }
            c if c.is_ascii_alphabetic() || c == '$' || c == '_' => {
                let start = i;
                while i < chars.len()
                    && (chars[i].is_ascii_alphanumeric() || matches!(chars[i], '$' | '_' | '.'))
                {
                    i += 1;
                }
                let word: String = chars[start..i].iter().collect();
                if chars.get(i) == Some(&'!') {
                    i += 1;
                    let cell_start = i;
                    while i < chars.len() && (chars[i].is_ascii_alphanumeric() || chars[i] == '$') {
                        i += 1;
                    }
                    let cell_str: String = chars[cell_start..i].iter().collect();
                    let (ext, sheet) = split_external_sheet(&word);
                    let (abs_col, col, abs_row, row) =
                        parse_col_row(&cell_str).ok_or_else(|| anyhow::anyhow!("bad sheet ref"))?;
                    out.push(Tok::Cell(CellRef {
                        sheet,
                        external_book: ext,
                        col,
                        row,
                        abs_col,
                        abs_row,
                        spill: false,
                    }));
                } else if chars.get(i) != Some(&'(')
                    && let Some((abs_col, col, abs_row, row)) = parse_col_row(&word)
                {
                    out.push(Tok::Cell(CellRef {
                        sheet: None,
                        external_book: None,
                        col,
                        row,
                        abs_col,
                        abs_row,
                        spill: false,
                    }));
                } else {
                    out.push(Tok::Ident(word));
                }
            }
            other => bail!("unexpected character in formula: {other:?}"),
        }
    }
    out.push(Tok::Eof);
    Ok(out)
}

struct Parser {
    tokens: Vec<Tok>,
    pos: usize,
}

impl Parser {
    fn peek(&self) -> &Tok {
        self.tokens.get(self.pos).unwrap_or(&Tok::Eof)
    }
    fn next(&mut self) -> Tok {
        let t = self.peek().clone();
        if self.pos < self.tokens.len() {
            self.pos += 1;
        }
        t
    }
    fn parse_bp(&mut self, min_bp: u8, depth: usize) -> Result<Expr> {
        ensure!(depth <= MAX_DEPTH, "formula depth limit");
        let mut lhs = match self.next() {
            Tok::Num(n) => Expr::Number(n),
            Tok::Str(s) => Expr::Text(s),
            Tok::ErrLit(e) => Expr::Error(e),
            Tok::Op("+") => Expr::Unary(UnOp::Plus, Box::new(self.parse_bp(50, depth + 1)?)),
            Tok::Op("-") => Expr::Unary(UnOp::Neg, Box::new(self.parse_bp(50, depth + 1)?)),
            Tok::LParen => {
                let inner = self.parse_bp(0, depth + 1)?;
                ensure!(matches!(self.next(), Tok::RParen), "missing ')'");
                inner
            }
            Tok::Cell(mut c) => {
                if matches!(self.peek(), Tok::Hash) {
                    self.next();
                    c.spill = true;
                }
                if matches!(self.peek(), Tok::Colon) {
                    self.next();
                    let Tok::Cell(mut end) = self.next() else {
                        bail!("expected cell after ':'");
                    };
                    if matches!(self.peek(), Tok::Hash) {
                        self.next();
                        end.spill = true;
                    }
                    Expr::Range(c, end)
                } else {
                    Expr::Ref(c)
                }
            }
            Tok::Ident(name) => {
                if matches!(self.peek(), Tok::LParen) {
                    self.next();
                    let mut args = Vec::new();
                    if !matches!(self.peek(), Tok::RParen) {
                        loop {
                            args.push(self.parse_bp(0, depth + 1)?);
                            if matches!(self.peek(), Tok::Sep) {
                                self.next();
                            } else {
                                break;
                            }
                        }
                    }
                    ensure!(matches!(self.next(), Tok::RParen), "missing ')' in call");
                    Expr::Call(name.to_ascii_uppercase(), args)
                } else if name.eq_ignore_ascii_case("TRUE") {
                    Expr::Bool(true)
                } else if name.eq_ignore_ascii_case("FALSE") {
                    Expr::Bool(false)
                } else {
                    bail!("unsupported identifier: {name}");
                }
            }
            other => bail!("unexpected token: {other:?}"),
        };

        while matches!(self.peek(), Tok::Pct) {
            self.next();
            lhs = Expr::Unary(UnOp::Percent, Box::new(lhs));
        }

        loop {
            let (op, lbp, rbp) = match self.peek() {
                Tok::Op("=") => (BinOp::Eq, 10, 11),
                Tok::Op("<>") => (BinOp::Ne, 10, 11),
                Tok::Op("<") => (BinOp::Lt, 10, 11),
                Tok::Op("<=") => (BinOp::Le, 10, 11),
                Tok::Op(">") => (BinOp::Gt, 10, 11),
                Tok::Op(">=") => (BinOp::Ge, 10, 11),
                Tok::Op("&") => (BinOp::Concat, 15, 16),
                Tok::Op("+") => (BinOp::Add, 20, 21),
                Tok::Op("-") => (BinOp::Sub, 20, 21),
                Tok::Op("*") => (BinOp::Mul, 30, 31),
                Tok::Op("/") => (BinOp::Div, 30, 31),
                Tok::Op("^") => (BinOp::Pow, 41, 40),
                _ => break,
            };
            if lbp < min_bp {
                break;
            }
            self.next();
            let rhs = self.parse_bp(rbp, depth + 1)?;
            lhs = Expr::Binary(op, Box::new(lhs), Box::new(rhs));
        }
        Ok(lhs)
    }
}

pub fn parse_formula(formula: &str) -> Result<Expr> {
    let tokens = tokenize(formula)?;
    let mut parser = Parser { tokens, pos: 0 };
    let expr = parser.parse_bp(0, 0)?;
    ensure!(matches!(parser.peek(), Tok::Eof), "trailing formula tokens");
    Ok(expr)
}
