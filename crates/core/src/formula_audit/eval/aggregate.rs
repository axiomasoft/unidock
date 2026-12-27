//! Aggregate, criteria-matching, and SUBTOTAL functions for formula evaluation.

use super::super::ast::Expr;
use super::super::decimal::{Decimal256, DecimalError};
use super::super::graph::contains_subtotal_call;
use super::{CellVal, EvalCtx, eval_expr, expand_range};

pub(super) fn parse_criteria_match(val: &CellVal, crit: &CellVal) -> bool {
    match crit {
        CellVal::Number(cn) => val.as_decimal() == Some(cn),
        CellVal::Bool(cb) => matches!(val, CellVal::Bool(b) if b == cb),
        CellVal::EmptyString | CellVal::Absent => {
            matches!(val, CellVal::EmptyString | CellVal::Absent)
        }
        CellVal::Text(s) => {
            for op in [">=", "<=", "<>", ">", "<", "="] {
                if let Some(rhs) = s.strip_prefix(op)
                    && let Ok(cn) = Decimal256::parse(rhs)
                    && let Some(vn) = val.as_decimal()
                {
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

pub(super) fn flatten_numbers(
    ctx: &EvalCtx<'_>,
    args: &[Expr],
    ignore_hidden: bool,
    skip_subtotal: bool,
) -> Result<Vec<Decimal256>, CellVal> {
    let mut out = Vec::new();
    for arg in args {
        match arg {
            Expr::Range(a, b) => {
                let refs = expand_range(a, b).map_err(CellVal::Error)?;
                for key in refs {
                    collect_number_cell(ctx, &key, ignore_hidden, skip_subtotal, &mut out)?;
                }
            }
            Expr::Ref(r) => {
                let key = r.a1();
                collect_number_cell(ctx, &key, ignore_hidden, skip_subtotal, &mut out)?;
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

fn collect_number_cell(
    ctx: &EvalCtx<'_>,
    key: &str,
    ignore_hidden: bool,
    skip_subtotal: bool,
    out: &mut Vec<Decimal256>,
) -> Result<(), CellVal> {
    if let Some(cell) = ctx.cells.get(key) {
        if ignore_hidden && cell.row_hidden {
            return Ok(());
        }
        if skip_subtotal && ctx.parsed.get(key).is_some_and(contains_subtotal_call) {
            return Ok(());
        }
    }
    match ctx.get_cell(key) {
        CellVal::Number(d) => out.push(d),
        CellVal::Error(e) => return Err(CellVal::Error(e)),
        CellVal::Gap(g) => return Err(CellVal::Gap(g)),
        _ => {}
    }
    Ok(())
}

pub(super) fn sum_decimals(nums: &[Decimal256]) -> Result<Decimal256, DecimalError> {
    let mut acc = Decimal256::zero();
    for n in nums {
        acc = acc.add(n)?;
    }
    Ok(acc)
}

pub(super) fn product_decimals(nums: &[Decimal256]) -> Result<Decimal256, DecimalError> {
    if nums.is_empty() {
        return Ok(Decimal256::zero());
    }
    let mut acc = Decimal256::from_i64(1);
    for n in nums {
        acc = acc.mul(n)?;
    }
    Ok(acc)
}

pub(super) fn eval_counta(ctx: &EvalCtx<'_>, args: &[Expr]) -> CellVal {
    let mut cnt = 0i64;
    for arg in args {
        match arg {
            Expr::Range(a, b) => {
                let Ok(keys) = expand_range(a, b) else {
                    return CellVal::Error("#REF!".into());
                };
                for key in keys {
                    match ctx.get_cell(&key) {
                        CellVal::Gap(g) => return CellVal::Gap(g),
                        CellVal::Absent | CellVal::EmptyString => {}
                        _ => cnt += 1,
                    }
                }
            }
            other => match eval_expr(ctx, other) {
                CellVal::Gap(g) => return CellVal::Gap(g),
                CellVal::Absent | CellVal::EmptyString => {}
                _ => cnt += 1,
            },
        }
    }
    CellVal::Number(Decimal256::from_i64(cnt))
}

fn eval_subtotal_counta(ctx: &EvalCtx<'_>, refs: &[Expr], ignore_hidden: bool) -> CellVal {
    let mut cnt = 0i64;
    for arg in refs {
        match arg {
            Expr::Range(a, b) => {
                let Ok(keys) = expand_range(a, b) else {
                    return CellVal::Error("#REF!".into());
                };
                for key in keys {
                    if let Err(stop) = counta_subtotal_cell(ctx, &key, ignore_hidden, &mut cnt) {
                        return stop;
                    }
                }
            }
            Expr::Ref(r) => {
                let key = r.a1();
                if let Err(stop) = counta_subtotal_cell(ctx, &key, ignore_hidden, &mut cnt) {
                    return stop;
                }
            }
            other => match eval_expr(ctx, other) {
                CellVal::Gap(g) => return CellVal::Gap(g),
                CellVal::Absent | CellVal::EmptyString => {}
                _ => cnt += 1,
            },
        }
    }
    CellVal::Number(Decimal256::from_i64(cnt))
}

fn counta_subtotal_cell(
    ctx: &EvalCtx<'_>,
    key: &str,
    ignore_hidden: bool,
    cnt: &mut i64,
) -> Result<(), CellVal> {
    if let Some(cell) = ctx.cells.get(key)
        && ignore_hidden
        && cell.row_hidden
    {
        return Ok(());
    }
    if ctx.parsed.get(key).is_some_and(contains_subtotal_call) {
        return Ok(());
    }
    match ctx.get_cell(key) {
        CellVal::Gap(g) => Err(CellVal::Gap(g)),
        CellVal::Absent | CellVal::EmptyString => Ok(()),
        _ => {
            *cnt += 1;
            Ok(())
        }
    }
}

pub(super) fn eval_subtotal(ctx: &EvalCtx<'_>, args: &[Expr]) -> CellVal {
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
    if func == 3 {
        return eval_subtotal_counta(ctx, refs, ignore_hidden);
    }
    let nums = match flatten_numbers(ctx, refs, ignore_hidden, true) {
        Ok(v) => v,
        Err(stop) => return stop,
    };
    match func {
        1 => {
            if nums.is_empty() {
                return CellVal::Error("#DIV/0!".into());
            }
            sum_decimals(&nums)
                .and_then(|s| s.div(&Decimal256::from_i64(nums.len() as i64)))
                .map(CellVal::Number)
                .unwrap_or_else(|e| CellVal::Error(e.to_string()))
        }
        2 => CellVal::Number(Decimal256::from_i64(nums.len() as i64)),
        4 => CellVal::Number(nums.into_iter().max().unwrap_or_else(Decimal256::zero)),
        5 => CellVal::Number(nums.into_iter().min().unwrap_or_else(Decimal256::zero)),
        6 => product_decimals(&nums)
            .map(CellVal::Number)
            .unwrap_or_else(|e| CellVal::Error(e.to_string())),
        9 => sum_decimals(&nums)
            .map(CellVal::Number)
            .unwrap_or_else(|e| CellVal::Error(e.to_string())),
        _ => CellVal::Error("#UNSUPPORTED_SUBTOTAL!".into()),
    }
}

pub(super) fn eval_sumif(ctx: &EvalCtx<'_>, args: &[Expr]) -> CellVal {
    if args.len() < 2 {
        return CellVal::Error("#VALUE!".into());
    }
    let Expr::Range(a1, b1) = &args[0] else {
        return CellVal::Error("#VALUE!".into());
    };
    let crit = eval_expr(ctx, &args[1]);
    if let CellVal::Gap(g) = crit {
        return CellVal::Gap(g);
    }
    if let CellVal::Error(e) = crit {
        return CellVal::Error(e);
    }
    let (sa, sb) = match args.get(2) {
        Some(Expr::Range(x, y)) => (x, y),
        _ => (a1, b1),
    };
    let (Ok(ckeys), Ok(skeys)) = (expand_range(a1, b1), expand_range(sa, sb)) else {
        return CellVal::Error("#REF!".into());
    };
    let mut sum = Decimal256::zero();
    for (ck, sk) in ckeys.iter().zip(skeys.iter()) {
        let cval = ctx.get_cell(ck);
        if let CellVal::Gap(g) = cval {
            return CellVal::Gap(g);
        }
        if parse_criteria_match(&cval, &crit) {
            match ctx.get_cell(sk) {
                CellVal::Gap(g) => return CellVal::Gap(g),
                CellVal::Error(e) => return CellVal::Error(e),
                CellVal::Number(d) => match sum.add(&d) {
                    Ok(next) => sum = next,
                    Err(e) => return CellVal::Error(e.to_string()),
                },
                _ => {}
            }
        }
    }
    CellVal::Number(sum)
}

pub(super) fn eval_sumifs(ctx: &EvalCtx<'_>, args: &[Expr]) -> CellVal {
    if args.len() < 3 || !(args.len() - 1).is_multiple_of(2) {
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
        let crit = eval_expr(ctx, &args[i + 1]);
        if let CellVal::Gap(g) = crit {
            return CellVal::Gap(g);
        }
        if let CellVal::Error(e) = crit {
            return CellVal::Error(e);
        }
        pairs.push((ckeys, crit));
        i += 2;
    }
    let mut sum = Decimal256::zero();
    for (idx, sk) in skeys.iter().enumerate() {
        let mut matched = true;
        for (ckeys, crit) in &pairs {
            let Some(ck) = ckeys.get(idx) else {
                matched = false;
                break;
            };
            let cval = ctx.get_cell(ck);
            if let CellVal::Gap(g) = cval {
                return CellVal::Gap(g);
            }
            if !parse_criteria_match(&cval, crit) {
                matched = false;
            }
        }
        if matched {
            match ctx.get_cell(sk) {
                CellVal::Gap(g) => return CellVal::Gap(g),
                CellVal::Error(e) => return CellVal::Error(e),
                CellVal::Number(d) => match sum.add(&d) {
                    Ok(next) => sum = next,
                    Err(e) => return CellVal::Error(e.to_string()),
                },
                _ => {}
            }
        }
    }
    CellVal::Number(sum)
}
