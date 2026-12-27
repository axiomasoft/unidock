//! Level-1 `Decimal256` formula evaluator and cache discrepancy auditor.

mod aggregate;
mod audit;
mod functions;
mod lookup;

pub use audit::audit_sheet;

use super::ast::{BinOp, CellRef, Expr, UnOp};
use super::decimal::Decimal256;
use functions::eval_call;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

pub const MAX_LOOKUP_ROWS: u32 = 10_000;
pub const MAX_CONCAT_BYTES: usize = 64 * 1024;

/// Strict 4-state cell value model (`0`, `""`, `absent`, `gap`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CellVal {
    Absent,
    EmptyString,
    Gap(String),
    Number(Decimal256),
    Bool(bool),
    Text(String),
    Error(String),
}

impl CellVal {
    pub fn as_decimal(&self) -> Option<&Decimal256> {
        match self {
            Self::Number(d) => Some(d),
            _ => None,
        }
    }

    pub fn is_truthy(&self) -> Result<bool, String> {
        match self {
            Self::Bool(b) => Ok(*b),
            Self::Number(d) => Ok(!d.is_zero()),
            Self::Absent | Self::EmptyString => Ok(false),
            Self::Error(e) => Err(e.clone()),
            Self::Gap(g) => Err(format!("GAP:{g}")),
            Self::Text(_) => Err("#VALUE!".into()),
        }
    }

    pub fn to_lexeme(&self) -> String {
        match self {
            Self::Number(d) => d.to_canonical_string(),
            Self::Bool(b) => if *b { "TRUE" } else { "FALSE" }.into(),
            Self::Text(s) => s.clone(),
            Self::EmptyString => String::new(),
            Self::Absent => String::new(),
            Self::Gap(g) => format!("GAP:{g}"),
            Self::Error(e) => e.clone(),
        }
    }
}

#[derive(Debug, Clone)]
pub struct AuditCell {
    pub cell: String,
    pub address: serde_json::Value,
    pub formula: Option<String>,
    pub cached: CellVal,
    pub row_hidden: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum AuditOutcome {
    Match {
        computed: String,
    },
    StaleCache {
        computed: String,
        cached: String,
    },
    MissingCache {
        computed: String,
    },
    Cycle {
        chain: Vec<String>,
    },
    ExternalLinkRefused,
    ExternalLinkCached,
    GapPropagated {
        reason: String,
    },
    ShadowOracleResult {
        value: String,
        precision_tag: String,
        engine: String,
    },
    UnsupportedFunction {
        name: String,
    },
    ParseError {
        detail: String,
    },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct AuditFinding {
    pub cell: String,
    pub address: serde_json::Value,
    pub outcome: AuditOutcome,
}

pub(super) struct EvalCtx<'a> {
    pub(super) cells: &'a BTreeMap<String, AuditCell>,
    pub(super) parsed: &'a BTreeMap<String, Expr>,
    pub(super) values: BTreeMap<String, CellVal>,
    pub(super) in_cycle: &'a BTreeSet<String>,
}

impl EvalCtx<'_> {
    pub(super) fn get_cell(&self, key: &str) -> CellVal {
        if self.in_cycle.contains(key) {
            return CellVal::Error("#CYCLE!".into());
        }
        if let Some(v) = self.values.get(key) {
            return v.clone();
        }
        self.cells
            .get(key)
            .map(|c| c.cached.clone())
            .unwrap_or(CellVal::Absent)
    }
}

pub(super) fn expand_range(a: &CellRef, b: &CellRef) -> Result<Vec<String>, String> {
    let (c1, c2) = (a.col.min(b.col), a.col.max(b.col));
    let (r1, r2) = (a.row.min(b.row), a.row.max(b.row));
    let count = u64::from(c2 - c1 + 1) * u64::from(r2 - r1 + 1);
    if count > 10_000 {
        return Err("#LIMIT!".into());
    }
    let mut out = Vec::with_capacity(count as usize);
    for r in r1..=r2 {
        for c in c1..=c2 {
            let col = unidock_model::column(c).map_err(|_| "#REF!".to_owned())?;
            out.push(format!("{col}{r}"));
        }
    }
    Ok(out)
}

pub(super) fn eval_expr(ctx: &EvalCtx<'_>, expr: &Expr) -> CellVal {
    match expr {
        Expr::Number(n) => Decimal256::parse(n)
            .map(CellVal::Number)
            .unwrap_or_else(|e| CellVal::Error(e.to_string())),
        Expr::Text(s) => CellVal::Text(s.clone()),
        Expr::Bool(b) => CellVal::Bool(*b),
        Expr::Error(e) => CellVal::Error(e.clone()),
        Expr::Ref(r) => ctx.get_cell(&r.a1()),
        Expr::Range(a, b) if a.col == b.col && a.row == b.row => ctx.get_cell(&a.a1()),
        Expr::Range(_, _) => CellVal::Error("#VALUE!".into()),
        Expr::Unary(op, inner) => eval_unary(ctx, op, inner),
        Expr::Binary(op, l, r) => eval_binary(ctx, op, l, r),
        Expr::Call(name, args) => eval_call(ctx, name, args),
    }
}

fn eval_unary(ctx: &EvalCtx<'_>, op: &UnOp, inner: &Expr) -> CellVal {
    let v = eval_expr(ctx, inner);
    match (op, v) {
        (UnOp::Plus, CellVal::Number(d)) => CellVal::Number(d),
        (UnOp::Neg, CellVal::Number(d)) => CellVal::Number(d.neg()),
        (UnOp::Percent, CellVal::Number(d)) => d
            .div(&Decimal256::from_i64(100))
            .map(CellVal::Number)
            .unwrap_or_else(|e| CellVal::Error(e.to_string())),
        (_, CellVal::Gap(g)) => CellVal::Gap(g),
        (_, CellVal::Error(e)) => CellVal::Error(e),
        _ => CellVal::Error("#VALUE!".into()),
    }
}

fn eval_binary(ctx: &EvalCtx<'_>, op: &BinOp, l: &Expr, r: &Expr) -> CellVal {
    let lv = eval_expr(ctx, l);
    let rv = eval_expr(ctx, r);
    if let CellVal::Gap(g) = lv {
        return CellVal::Gap(g);
    }
    if let CellVal::Gap(g) = rv {
        return CellVal::Gap(g);
    }
    if let CellVal::Error(e) = lv {
        return CellVal::Error(e);
    }
    if let CellVal::Error(e) = rv {
        return CellVal::Error(e);
    }
    match op {
        BinOp::Concat => {
            let ls = lv.to_lexeme();
            let rs = rv.to_lexeme();
            if ls.len().saturating_add(rs.len()) > MAX_CONCAT_BYTES {
                return CellVal::Error("#LIMIT!".into());
            }
            let mut out = String::with_capacity(ls.len() + rs.len());
            out.push_str(&ls);
            out.push_str(&rs);
            return CellVal::Text(out);
        }
        BinOp::Eq => return CellVal::Bool(lv == rv),
        BinOp::Ne => return CellVal::Bool(lv != rv),
        _ => {}
    }
    let (ln, rn) = match (lv, rv) {
        (CellVal::Number(a), CellVal::Number(b)) => (a, b),
        (CellVal::Absent, CellVal::Number(b)) => (Decimal256::zero(), b),
        (CellVal::Number(a), CellVal::Absent) => (a, Decimal256::zero()),
        _ => return CellVal::Error("#VALUE!".into()),
    };
    match op {
        BinOp::Add => ln
            .add(&rn)
            .map(CellVal::Number)
            .unwrap_or_else(|e| CellVal::Error(e.to_string())),
        BinOp::Sub => ln
            .sub(&rn)
            .map(CellVal::Number)
            .unwrap_or_else(|e| CellVal::Error(e.to_string())),
        BinOp::Mul => ln
            .mul(&rn)
            .map(CellVal::Number)
            .unwrap_or_else(|e| CellVal::Error(e.to_string())),
        BinOp::Div => ln
            .div(&rn)
            .map(CellVal::Number)
            .unwrap_or_else(|e| CellVal::Error(e.to_string())),
        BinOp::Pow => match rn.to_i64_trunc() {
            Some(exp) if Decimal256::from_i64(exp) == rn => match i32::try_from(exp) {
                Ok(e32) => ln
                    .pow_int(e32)
                    .map(CellVal::Number)
                    .unwrap_or_else(|e| CellVal::Error(e.to_string())),
                Err(_) => CellVal::Error("#NUM!".into()),
            },
            _ => CellVal::Error("#NUM!".into()),
        },
        BinOp::Lt => CellVal::Bool(ln < rn),
        BinOp::Le => CellVal::Bool(ln <= rn),
        BinOp::Gt => CellVal::Bool(ln > rn),
        BinOp::Ge => CellVal::Bool(ln >= rn),
        _ => unreachable!(),
    }
}
