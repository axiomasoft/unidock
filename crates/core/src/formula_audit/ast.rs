//! Bounded recursive-descent parser and AST types for Excel & OpenFormula expressions.

use super::lexer::{Tok, tokenize};
use anyhow::{Result, bail, ensure};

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
