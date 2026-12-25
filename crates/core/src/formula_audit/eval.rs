//! Level-1 `Decimal256` formula evaluator and cache discrepancy auditor.

use super::ast::{BinOp, CellRef, Expr, UnOp, parse_formula};
use super::decimal::Decimal256;
use super::graph::{analyze_graph, collect_dependencies, contains_subtotal_call, has_external_ref};
use super::oracle::{
    ExternalLinkPolicy, LEVEL2_FUNCTIONS, OracleConfig, OracleRequest, PRECISION_TAG_IEEE754,
    ShadowFormulaOracle, call_oracle_tagged,
};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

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

struct EvalCtx<'a> {
    cells: &'a BTreeMap<String, AuditCell>,
    parsed: &'a BTreeMap<String, Expr>,
    values: BTreeMap<String, CellVal>,
    in_cycle: &'a BTreeSet<String>,
}

fn expand_range(a: &CellRef, b: &CellRef) -> Result<Vec<String>, String> {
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

fn parse_criteria_match(val: &CellVal, crit: &CellVal) -> bool {
    match crit {
        CellVal::Number(cn) => val.as_decimal() == Some(cn),
        CellVal::Bool(cb) => matches!(val, CellVal::Bool(b) if b == cb),
        CellVal::EmptyString | CellVal::Absent => {
            matches!(val, CellVal::EmptyString | CellVal::Absent)
        }
        CellVal::Text(s) => {
            for (op, len) in [
                (">=", 2),
                ("<=", 2),
                ("<>", 2),
                (">", 1),
                ("<", 1),
                ("=", 1),
            ] {
                if let Some(rhs) = s.strip_prefix(op)
                    && let Ok(cn) = Decimal256::parse(rhs)
                    && let Some(vn) = val.as_decimal()
                {
                    let _ = len;
                    return match op {
                        ">=" => vn >= &cn,
                        "<=" => vn <= &cn,
                        "<>" => vn != &cn,
                        ">" => vn > &cn,
                        "<" => vn < &cn,
                        "=" => vn == &cn,
                        _ => false,
                    };
                }
            }
            val.to_lexeme().eq_ignore_ascii_case(s)
        }
        _ => false,
    }
}

fn flatten_numbers(ctx: &EvalCtx<'_>, args: &[Expr], ignore_hidden: bool, skip_subtotal: bool) -> Result<Vec<Decimal256>, CellVal> {
    let mut out = Vec::new();
    for arg in args {
        match arg {
            Expr::Range(a, b) => {
                let refs = expand_range(a, b).map_err(CellVal::Error)?;
                for key in refs {
                    if let Some(cell) = ctx.cells.get(&key) {
                        if ignore_hidden && cell.row_hidden {
                            continue;
                        }
                        if skip_subtotal
                            && ctx.parsed.get(&key).is_some_and(contains_subtotal_call)
                        {
                            continue;
                        }
                    }
                    match ctx.get_cell(&key) {
                        CellVal::Number(d) => out.push(d),
                        CellVal::Error(e) => return Err(CellVal::Error(e)),
                        CellVal::Gap(g) => return Err(CellVal::Gap(g)),
                        _ => {}
                    }
                }
            }
            Expr::Ref(r) => {
                let key = r.a1();
                if let Some(cell) = ctx.cells.get(&key) {
                    if ignore_hidden && cell.row_hidden {
                        continue;
                    }
                    if skip_subtotal
                        && ctx.parsed.get(&key).is_some_and(contains_subtotal_call)
                    {
                        continue;
                    }
                }
                match ctx.get_cell(&key) {
                    CellVal::Number(d) => out.push(d),
                    CellVal::Error(e) => return Err(CellVal::Error(e)),
                    CellVal::Gap(g) => return Err(CellVal::Gap(g)),
                    _ => {}
                }
            }
            other => match eval_expr(ctx, other) {
                CellVal::Number(d) => out.push(d),
                CellVal::Error(e) => return Err(CellVal::Error(e)),
                CellVal::Gap(g) => return Err(CellVal::Gap(g)),
                _ => {}
            },
        }
    }
    Ok(out)
}

impl EvalCtx<'_> {
    fn get_cell(&self, key: &str) -> CellVal {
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

fn eval_subtotal(ctx: &EvalCtx<'_>, args: &[Expr]) -> CellVal {
    let Some(code_expr) = args.first() else {
        return CellVal::Error("#VALUE!".into());
    };
    let code = match eval_expr(ctx, code_expr) {
        CellVal::Number(d) => d.to_i64_trunc().unwrap_or(-1),
        other => return other,
    };
    let ignore_hidden = (101..=111).contains(&code);
    let func = if ignore_hidden { code - 100 } else { code };
    if !(1..=11).contains(&func) {
        return CellVal::Error("#VALUE!".into());
    }
    let refs = &args[1..];
    let nums = match flatten_numbers(ctx, refs, ignore_hidden, true) {
        Ok(v) => v,
        Err(stop) => return stop,
    };
    match func {
        1 => {
            // AVERAGE
            if nums.is_empty() {
                return CellVal::Error("#DIV/0!".into());
            }
            let sum = nums
                .iter()
                .fold(Decimal256::zero(), |a, b| a.add(b));
            sum.div(&Decimal256::from_i64(nums.len() as i64))
                .map(CellVal::Number)
                .unwrap_or_else(|e| CellVal::Error(e.to_string()))
        }
        2 => CellVal::Number(Decimal256::from_i64(nums.len() as i64)),
        3 => {
            // COUNTA (non-empty, skipping hidden if 103 and nested SUBTOTAL)
            let mut cnt = 0i64;
            for arg in refs {
                if let Expr::Range(a, b) = arg
                    && let Ok(keys) = expand_range(a, b)
                {
                    for key in keys {
                        if let Some(cell) = ctx.cells.get(&key)
                            && ignore_hidden
                            && cell.row_hidden
                        {
                            continue;
                        }
                        if ctx.parsed.get(&key).is_some_and(contains_subtotal_call) {
                            continue;
                        }
                        if !matches!(ctx.get_cell(&key), CellVal::Absent | CellVal::EmptyString) {
                            cnt += 1;
                        }
                    }
                }
            }
            CellVal::Number(Decimal256::from_i64(cnt))
        }
        4 => CellVal::Number(nums.into_iter().max().unwrap_or_else(Decimal256::zero)),
        5 => CellVal::Number(nums.into_iter().min().unwrap_or_else(Decimal256::zero)),
        6 => {
            let p = if nums.is_empty() {
                Decimal256::zero()
            } else {
                nums.iter()
                    .fold(Decimal256::from_i64(1), |a, b| a.mul(b))
            };
            CellVal::Number(p)
        }
        9 => CellVal::Number(nums.iter().fold(Decimal256::zero(), |a, b| a.add(b))),
        _ => CellVal::Error("#UNSUPPORTED_SUBTOTAL!".into()),
    }
}

fn eval_call(ctx: &EvalCtx<'_>, name: &str, args: &[Expr]) -> CellVal {
    match name {
        "SUM" => match flatten_numbers(ctx, args, false, false) {
            Ok(nums) => CellVal::Number(nums.iter().fold(Decimal256::zero(), |a, b| a.add(b))),
            Err(stop) => stop,
        },
        "PRODUCT" => match flatten_numbers(ctx, args, false, false) {
            Ok(nums) if nums.is_empty() => CellVal::Number(Decimal256::zero()),
            Ok(nums) => CellVal::Number(
                nums.iter()
                    .fold(Decimal256::from_i64(1), |a, b| a.mul(b)),
            ),
            Err(stop) => stop,
        },
        "AVERAGE" => match flatten_numbers(ctx, args, false, false) {
            Ok(nums) if nums.is_empty() => CellVal::Error("#DIV/0!".into()),
            Ok(nums) => {
                let sum = nums.iter().fold(Decimal256::zero(), |a, b| a.add(b));
                sum.div(&Decimal256::from_i64(nums.len() as i64))
                    .map(CellVal::Number)
                    .unwrap_or_else(|e| CellVal::Error(e.to_string()))
            }
            Err(stop) => stop,
        },
        "MIN" => match flatten_numbers(ctx, args, false, false) {
            Ok(nums) => CellVal::Number(nums.into_iter().min().unwrap_or_else(Decimal256::zero)),
            Err(stop) => stop,
        },
        "MAX" => match flatten_numbers(ctx, args, false, false) {
            Ok(nums) => CellVal::Number(nums.into_iter().max().unwrap_or_else(Decimal256::zero)),
            Err(stop) => stop,
        },
        "COUNT" => match flatten_numbers(ctx, args, false, false) {
            Ok(nums) => CellVal::Number(Decimal256::from_i64(nums.len() as i64)),
            Err(stop) => stop,
        },
        "COUNTA" => {
            let mut cnt = 0i64;
            for arg in args {
                if let Expr::Range(a, b) = arg
                    && let Ok(keys) = expand_range(a, b)
                {
                    for key in keys {
                        if !matches!(ctx.get_cell(&key), CellVal::Absent | CellVal::EmptyString) {
                            cnt += 1;
                        }
                    }
                } else if !matches!(eval_expr(ctx, arg), CellVal::Absent | CellVal::EmptyString) {
                    cnt += 1;
                }
            }
            CellVal::Number(Decimal256::from_i64(cnt))
        }
        "ABS" => match args.first().map(|a| eval_expr(ctx, a)) {
            Some(CellVal::Number(d)) => CellVal::Number(d.abs()),
            Some(CellVal::Gap(g)) => CellVal::Gap(g),
            Some(CellVal::Error(e)) => CellVal::Error(e),
            _ => CellVal::Error("#VALUE!".into()),
        },
        "INT" => match args.first().map(|a| eval_expr(ctx, a)) {
            Some(CellVal::Number(d)) => CellVal::Number(d.floor_int()),
            Some(other) => other,
            None => CellVal::Error("#VALUE!".into()),
        },
        "ROUND" | "ROUNDUP" | "ROUNDDOWN" | "TRUNC" => {
            let Some(v_expr) = args.first() else {
                return CellVal::Error("#VALUE!".into());
            };
            let v = match eval_expr(ctx, v_expr) {
                CellVal::Number(d) => d,
                other => return other,
            };
            let places = match args.get(1) {
                Some(p) => match eval_expr(ctx, p) {
                    CellVal::Number(d) => d.to_i64_trunc().unwrap_or(0) as i32,
                    other => return other,
                },
                None => 0,
            };
            let res = match name {
                "ROUND" => v.round_half_up(places),
                "ROUNDUP" => v.round_up_from_zero(places),
                _ => v.round_down_to_zero(places),
            };
            CellVal::Number(res)
        }
        "IF" => {
            let Some(cond) = args.first() else {
                return CellVal::Error("#VALUE!".into());
            };
            match eval_expr(ctx, cond).is_truthy() {
                Ok(true) => args.get(1).map(|e| eval_expr(ctx, e)).unwrap_or(CellVal::Bool(true)),
                Ok(false) => args.get(2).map(|e| eval_expr(ctx, e)).unwrap_or(CellVal::Bool(false)),
                Err(e) => CellVal::Error(e),
            }
        }
        "IFERROR" => {
            let Some(first) = args.first() else {
                return CellVal::Error("#VALUE!".into());
            };
            let v = eval_expr(ctx, first);
            if matches!(v, CellVal::Error(_)) {
                args.get(1).map(|e| eval_expr(ctx, e)).unwrap_or(CellVal::EmptyString)
            } else {
                v
            }
        }
        "IFS" => {
            let mut i = 0;
            while i + 1 < args.len() {
                match eval_expr(ctx, &args[i]).is_truthy() {
                    Ok(true) => return eval_expr(ctx, &args[i + 1]),
                    Ok(false) => i += 2,
                    Err(e) => return CellVal::Error(e),
                }
            }
            CellVal::Error("#N/A".into())
        }
        "AND" => {
            let mut res = true;
            for a in args {
                match eval_expr(ctx, a).is_truthy() {
                    Ok(b) => res &= b,
                    Err(e) => return CellVal::Error(e),
                }
            }
            CellVal::Bool(res)
        }
        "OR" => {
            let mut res = false;
            for a in args {
                match eval_expr(ctx, a).is_truthy() {
                    Ok(b) => res |= b,
                    Err(e) => return CellVal::Error(e),
                }
            }
            CellVal::Bool(res)
        }
        "NOT" => match args.first().map(|a| eval_expr(ctx, a).is_truthy()) {
            Some(Ok(b)) => CellVal::Bool(!b),
            Some(Err(e)) => CellVal::Error(e),
            None => CellVal::Error("#VALUE!".into()),
        },
        "SUMIF" => {
            if args.len() < 2 {
                return CellVal::Error("#VALUE!".into());
            }
            let (Expr::Range(a1, b1), crit) = (&args[0], eval_expr(ctx, &args[1])) else {
                return CellVal::Error("#VALUE!".into());
            };
            let (sa, sb) = match args.get(2) {
                Some(Expr::Range(x, y)) => (x, y),
                _ => (a1, b1),
            };
            let (Ok(ckeys), Ok(skeys)) = (expand_range(a1, b1), expand_range(sa, sb)) else {
                return CellVal::Error("#REF!".into());
            };
            let mut sum = Decimal256::zero();
            for (ck, sk) in ckeys.iter().zip(skeys.iter()) {
                if parse_criteria_match(&ctx.get_cell(ck), &crit)
                    && let CellVal::Number(d) = ctx.get_cell(sk)
                {
                    sum = sum.add(&d);
                }
            }
            CellVal::Number(sum)
        }
        "SUMIFS" => {
            if args.len() < 3 || (args.len() - 1) % 2 != 0 {
                return CellVal::Error("#VALUE!".into());
            }
            let Expr::Range(sa, sb) = &args[0] else {
                return CellVal::Error("#VALUE!".into());
            };
            let Ok(skeys) = expand_range(sa, sb) else {
                return CellVal::Error("#REF!".into());
            };
            let mut pairs = Vec::new();
            let mut i = 1;
            while i + 1 < args.len() {
                let Expr::Range(ca, cb) = &args[i] else {
                    return CellVal::Error("#VALUE!".into());
                };
                let Ok(ckeys) = expand_range(ca, cb) else {
                    return CellVal::Error("#REF!".into());
                };
                pairs.push((ckeys, eval_expr(ctx, &args[i + 1])));
                i += 2;
            }
            let mut sum = Decimal256::zero();
            for (idx, sk) in skeys.iter().enumerate() {
                let matched = pairs.iter().all(|(ckeys, crit)| {
                    ckeys
                        .get(idx)
                        .is_some_and(|ck| parse_criteria_match(&ctx.get_cell(ck), crit))
                });
                if matched
                    && let CellVal::Number(d) = ctx.get_cell(sk)
                {
                    sum = sum.add(&d);
                }
            }
            CellVal::Number(sum)
        }
        "VLOOKUP" => {
            if args.len() < 3 {
                return CellVal::Error("#VALUE!".into());
            }
            let needle = eval_expr(ctx, &args[0]);
            let Expr::Range(a, b) = &args[1] else {
                return CellVal::Error("#VALUE!".into());
            };
            let col_idx = match eval_expr(ctx, &args[2]) {
                CellVal::Number(d) => d.to_i64_trunc().unwrap_or(0) as u32,
                _ => return CellVal::Error("#VALUE!".into()),
            };
            let exact = args
                .get(3)
                .map(|e| !eval_expr(ctx, e).is_truthy().unwrap_or(true))
                .unwrap_or(false);
            let (c1, c2) = (a.col.min(b.col), a.col.max(b.col));
            let (r1, r2) = (a.row.min(b.row), a.row.max(b.row));
            if col_idx == 0 || c1 + col_idx - 1 > c2 {
                return CellVal::Error("#REF!".into());
            }
            let target_col = unidock_model::column(c1 + col_idx - 1).unwrap_or_default();
            let key_col = unidock_model::column(c1).unwrap_or_default();
            if exact {
                for r in r1..=r2 {
                    let kv = ctx.get_cell(&format!("{key_col}{r}"));
                    if kv == needle {
                        return ctx.get_cell(&format!("{target_col}{r}"));
                    }
                }
                CellVal::Error("#N/A".into())
            } else {
                let mut best: Option<u32> = None;
                for r in r1..=r2 {
                    let kv = ctx.get_cell(&format!("{key_col}{r}"));
                    if let (CellVal::Number(a), CellVal::Number(b)) = (&kv, &needle)
                        && a <= b
                    {
                        best = Some(r);
                    }
                }
                match best {
                    Some(r) => ctx.get_cell(&format!("{target_col}{r}")),
                    None => CellVal::Error("#N/A".into()),
                }
            }
        }
        "MATCH" => {
            if args.len() < 2 {
                return CellVal::Error("#VALUE!".into());
            }
            let needle = eval_expr(ctx, &args[0]);
            let Expr::Range(a, b) = &args[1] else {
                return CellVal::Error("#VALUE!".into());
            };
            let Ok(keys) = expand_range(a, b) else {
                return CellVal::Error("#REF!".into());
            };
            for (i, k) in keys.iter().enumerate() {
                if ctx.get_cell(k) == needle {
                    return CellVal::Number(Decimal256::from_i64((i + 1) as i64));
                }
            }
            CellVal::Error("#N/A".into())
        }
        "INDEX" => {
            if args.len() < 2 {
                return CellVal::Error("#VALUE!".into());
            }
            let Expr::Range(a, b) = &args[0] else {
                return CellVal::Error("#VALUE!".into());
            };
            let r_off = match eval_expr(ctx, &args[1]) {
                CellVal::Number(d) => d.to_i64_trunc().unwrap_or(0) as u32,
                _ => return CellVal::Error("#VALUE!".into()),
            };
            let c_off = match args.get(2) {
                Some(e) => match eval_expr(ctx, e) {
                    CellVal::Number(d) => d.to_i64_trunc().unwrap_or(0) as u32,
                    _ => return CellVal::Error("#VALUE!".into()),
                },
                None => 1,
            };
            let (c1, c2) = (a.col.min(b.col), a.col.max(b.col));
            let (r1, r2) = (a.row.min(b.row), a.row.max(b.row));
            if r_off == 0 || c_off == 0 || r1 + r_off - 1 > r2 || c1 + c_off - 1 > c2 {
                return CellVal::Error("#REF!".into());
            }
            let col = unidock_model::column(c1 + c_off - 1).unwrap_or_default();
            ctx.get_cell(&format!("{col}{}", r1 + r_off - 1))
        }
        "SUBTOTAL" => eval_subtotal(ctx, args),
        other => CellVal::Error(format!("#UNSUPPORTED:{other}")),
    }
}

fn eval_expr(ctx: &EvalCtx<'_>, expr: &Expr) -> CellVal {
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
        Expr::Unary(op, inner) => {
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
        Expr::Binary(op, l, r) => {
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
                    return CellVal::Text(format!("{}{}", lv.to_lexeme(), rv.to_lexeme()));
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
                BinOp::Add => CellVal::Number(ln.add(&rn)),
                BinOp::Sub => CellVal::Number(ln.sub(&rn)),
                BinOp::Mul => CellVal::Number(ln.mul(&rn)),
                BinOp::Div => ln
                    .div(&rn)
                    .map(CellVal::Number)
                    .unwrap_or_else(|e| CellVal::Error(e.to_string())),
                BinOp::Pow => match rn.to_i64_trunc() {
                    Some(exp) if Decimal256::from_i64(exp) == rn => ln
                        .pow_int(exp as i32)
                        .map(CellVal::Number)
                        .unwrap_or_else(|e| CellVal::Error(e.to_string())),
                    _ => CellVal::Error("#NUM!".into()),
                },
                BinOp::Lt => CellVal::Bool(ln < rn),
                BinOp::Le => CellVal::Bool(ln <= rn),
                BinOp::Gt => CellVal::Bool(ln > rn),
                BinOp::Ge => CellVal::Bool(ln >= rn),
                _ => unreachable!(),
            }
        }
        Expr::Call(name, args) => eval_call(ctx, name, args),
    }
}

fn first_unsupported_fn(expr: &Expr) -> Option<String> {
    match expr {
        Expr::Call(name, args) => {
            if LEVEL2_FUNCTIONS.contains(&name.as_str()) {
                return Some(name.clone());
            }
            for a in args {
                if let Some(found) = first_unsupported_fn(a) {
                    return Some(found);
                }
            }
            None
        }
        Expr::Unary(_, inner) => first_unsupported_fn(inner),
        Expr::Binary(_, l, r) => first_unsupported_fn(l).or_else(|| first_unsupported_fn(r)),
        _ => None,
    }
}

/// Runs the 2-tier formula auditor over a sheet's cells (strictly outside DB transactions).
pub fn audit_sheet(
    cells: &BTreeMap<String, AuditCell>,
    oracle: Option<&dyn ShadowFormulaOracle>,
    config: &OracleConfig,
) -> Vec<AuditFinding> {
    let mut parsed = BTreeMap::new();
    let mut deps = BTreeMap::new();
    let mut parse_errors = BTreeMap::new();

    for (key, cell) in cells {
        let Some(src) = &cell.formula else {
            continue;
        };
        match parse_formula(src) {
            Ok(expr) => {
                let mut d = BTreeSet::new();
                collect_dependencies(&expr, &mut d);
                deps.insert(key.clone(), d);
                parsed.insert(key.clone(), expr);
            }
            Err(e) => {
                parse_errors.insert(key.clone(), e.to_string());
            }
        }
    }

    let plan = analyze_graph(&deps);
    let mut ctx = EvalCtx {
        cells,
        parsed: &parsed,
        values: cells
            .iter()
            .filter(|(_, c)| c.formula.is_none())
            .map(|(k, c)| (k.clone(), c.cached.clone()))
            .collect(),
        in_cycle: &plan.in_cycle,
    };

    let mut findings = Vec::new();
    let mut eval_keys: Vec<String> = plan.topo_order.clone();
    for k in parsed.keys() {
        if !eval_keys.contains(k) {
            eval_keys.push(k.clone());
        }
    }

    for key in eval_keys {
        let Some(cell) = cells.get(&key) else {
            continue;
        };
        let Some(expr) = parsed.get(&key) else {
            continue;
        };
        let outcome = if plan.in_cycle.contains(&key) {
            let chain = plan
                .cycles
                .iter()
                .find(|c| c.contains(&key))
                .cloned()
                .unwrap_or_else(|| vec![key.clone()]);
            AuditOutcome::Cycle { chain }
        } else if has_external_ref(expr) {
            match config.external_links {
                ExternalLinkPolicy::Refuse => AuditOutcome::ExternalLinkRefused,
                ExternalLinkPolicy::Cached => AuditOutcome::ExternalLinkCached,
            }
        } else if let Some(fn_name) = first_unsupported_fn(expr) {
            if let Some(or) = oracle
                && let Some(src) = &cell.formula
            {
                let req = OracleRequest {
                    cell: key.clone(),
                    formula: src.clone(),
                    config: config.clone(),
                };
                match call_oracle_tagged(or, &req) {
                    Ok(resp) => AuditOutcome::ShadowOracleResult {
                        value: resp.value_lexeme,
                        precision_tag: PRECISION_TAG_IEEE754.to_owned(),
                        engine: resp.engine,
                    },
                    Err(_) => AuditOutcome::UnsupportedFunction { name: fn_name },
                }
            } else {
                AuditOutcome::UnsupportedFunction { name: fn_name }
            }
        } else {
            let computed = eval_expr(&ctx, expr);
            ctx.values.insert(key.clone(), computed.clone());
            match &computed {
                CellVal::Gap(reason) => AuditOutcome::GapPropagated {
                    reason: reason.clone(),
                },
                CellVal::Error(e) if e.starts_with("#UNSUPPORTED:") => {
                    AuditOutcome::UnsupportedFunction {
                        name: e.trim_start_matches("#UNSUPPORTED:").to_owned(),
                    }
                }
                _ => match &cell.cached {
                    CellVal::Absent => AuditOutcome::MissingCache {
                        computed: computed.to_lexeme(),
                    },
                    CellVal::Gap(reason) => AuditOutcome::GapPropagated {
                        reason: reason.clone(),
                    },
                    cached if cached == &computed => AuditOutcome::Match {
                        computed: computed.to_lexeme(),
                    },
                    cached => AuditOutcome::StaleCache {
                        computed: computed.to_lexeme(),
                        cached: cached.to_lexeme(),
                    },
                },
            }
        };
        findings.push(AuditFinding {
            cell: key,
            address: cell.address.clone(),
            outcome,
        });
    }

    for (key, detail) in parse_errors {
        let addr = cells[&key].address.clone();
        findings.push(AuditFinding {
            cell: key,
            address: addr,
            outcome: AuditOutcome::ParseError { detail },
        });
    }
    findings
}
