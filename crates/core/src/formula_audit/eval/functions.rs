//! Built-in function dispatch for Level-1 formula evaluation.

use super::super::ast::Expr;
use super::super::decimal::Decimal256;
use super::aggregate::{
    eval_counta, eval_subtotal, eval_sumif, eval_sumifs, flatten_numbers, product_decimals,
    sum_decimals,
};
use super::lookup::{eval_index, eval_match, eval_vlookup};
use super::{CellVal, EvalCtx, eval_expr};

fn eval_round(ctx: &EvalCtx<'_>, name: &str, args: &[Expr]) -> CellVal {
    let Some(v_expr) = args.first() else {
        return CellVal::Error("#VALUE!".into());
    };
    let v = match eval_expr(ctx, v_expr) {
        CellVal::Number(d) => d,
        other => return other,
    };
    let places = match args.get(1) {
        Some(p) => match eval_expr(ctx, p) {
            CellVal::Number(d) => match d.to_i64_trunc().and_then(|n| i32::try_from(n).ok()) {
                Some(pl) => pl,
                None => return CellVal::Error("#NUM!".into()),
            },
            other => return other,
        },
        None => 0,
    };
    let res = match name {
        "ROUND" => v.round_half_up(places),
        "ROUNDUP" => v.round_up_from_zero(places),
        _ => v.round_down_to_zero(places),
    };
    res.map(CellVal::Number)
        .unwrap_or_else(|e| CellVal::Error(e.to_string()))
}

fn eval_logic(ctx: &EvalCtx<'_>, name: &str, args: &[Expr]) -> CellVal {
    match name {
        "IF" => {
            let Some(cond) = args.first() else {
                return CellVal::Error("#VALUE!".into());
            };
            match eval_expr(ctx, cond).is_truthy() {
                Ok(true) => args
                    .get(1)
                    .map(|e| eval_expr(ctx, e))
                    .unwrap_or(CellVal::Bool(true)),
                Ok(false) => args
                    .get(2)
                    .map(|e| eval_expr(ctx, e))
                    .unwrap_or(CellVal::Bool(false)),
                Err(e) => CellVal::Error(e),
            }
        }
        "IFERROR" => {
            let Some(first) = args.first() else {
                return CellVal::Error("#VALUE!".into());
            };
            let v = eval_expr(ctx, first);
            if matches!(v, CellVal::Error(_)) {
                args.get(1)
                    .map(|e| eval_expr(ctx, e))
                    .unwrap_or(CellVal::EmptyString)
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
        _ => unreachable!(),
    }
}

pub(super) fn eval_call(ctx: &EvalCtx<'_>, name: &str, args: &[Expr]) -> CellVal {
    match name {
        "SUM" => match flatten_numbers(ctx, args, false, false) {
            Ok(nums) => sum_decimals(&nums)
                .map(CellVal::Number)
                .unwrap_or_else(|e| CellVal::Error(e.to_string())),
            Err(stop) => stop,
        },
        "PRODUCT" => match flatten_numbers(ctx, args, false, false) {
            Ok(nums) => product_decimals(&nums)
                .map(CellVal::Number)
                .unwrap_or_else(|e| CellVal::Error(e.to_string())),
            Err(stop) => stop,
        },
        "AVERAGE" => match flatten_numbers(ctx, args, false, false) {
            Ok(nums) if nums.is_empty() => CellVal::Error("#DIV/0!".into()),
            Ok(nums) => sum_decimals(&nums)
                .and_then(|s| s.div(&Decimal256::from_i64(nums.len() as i64)))
                .map(CellVal::Number)
                .unwrap_or_else(|e| CellVal::Error(e.to_string())),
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
        "COUNTA" => eval_counta(ctx, args),
        "ABS" => match args.first().map(|a| eval_expr(ctx, a)) {
            Some(CellVal::Number(d)) => CellVal::Number(d.abs()),
            Some(CellVal::Gap(g)) => CellVal::Gap(g),
            Some(CellVal::Error(e)) => CellVal::Error(e),
            _ => CellVal::Error("#VALUE!".into()),
        },
        "INT" => match args.first().map(|a| eval_expr(ctx, a)) {
            Some(CellVal::Number(d)) => d
                .floor_int()
                .map(CellVal::Number)
                .unwrap_or_else(|e| CellVal::Error(e.to_string())),
            Some(other) => other,
            None => CellVal::Error("#VALUE!".into()),
        },
        "ROUND" | "ROUNDUP" | "ROUNDDOWN" | "TRUNC" => eval_round(ctx, name, args),
        "IF" | "IFERROR" | "IFS" | "AND" | "OR" | "NOT" => eval_logic(ctx, name, args),
        "SUMIF" => eval_sumif(ctx, args),
        "SUMIFS" => eval_sumifs(ctx, args),
        "VLOOKUP" => eval_vlookup(ctx, args),
        "MATCH" => eval_match(ctx, args),
        "INDEX" => eval_index(ctx, args),
        "SUBTOTAL" => eval_subtotal(ctx, args),
        other => CellVal::Error(format!("#UNSUPPORTED:{other}")),
    }
}
