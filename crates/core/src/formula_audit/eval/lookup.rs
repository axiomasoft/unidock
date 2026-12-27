//! Lookup and indexing functions (`VLOOKUP`, `MATCH`, `INDEX`).

use super::super::ast::Expr;
use super::super::decimal::Decimal256;
use super::{CellVal, EvalCtx, MAX_LOOKUP_ROWS, eval_expr, expand_range};

fn to_positive_u32_index(val: &CellVal) -> Result<u32, CellVal> {
    match val {
        CellVal::Number(d) => {
            let n = d
                .to_i64_trunc()
                .ok_or_else(|| CellVal::Error("#VALUE!".into()))?;
            if n <= 0 {
                return Err(CellVal::Error("#VALUE!".into()));
            }
            u32::try_from(n).map_err(|_| CellVal::Error("#REF!".into()))
        }
        CellVal::Gap(g) => Err(CellVal::Gap(g.clone())),
        CellVal::Error(e) => Err(CellVal::Error(e.clone())),
        _ => Err(CellVal::Error("#VALUE!".into())),
    }
}

pub(super) fn eval_vlookup(ctx: &EvalCtx<'_>, args: &[Expr]) -> CellVal {
    if args.len() < 3 {
        return CellVal::Error("#VALUE!".into());
    }
    let needle = eval_expr(ctx, &args[0]);
    if let CellVal::Gap(g) = needle {
        return CellVal::Gap(g);
    }
    if let CellVal::Error(e) = needle {
        return CellVal::Error(e);
    }
    let Expr::Range(a, b) = &args[1] else {
        return CellVal::Error("#VALUE!".into());
    };
    let col_idx = match to_positive_u32_index(&eval_expr(ctx, &args[2])) {
        Ok(v) => v,
        Err(e) => return e,
    };
    let exact = args
        .get(3)
        .map(|e| !eval_expr(ctx, e).is_truthy().unwrap_or(true))
        .unwrap_or(false);
    let (c1, c2) = (a.col.min(b.col), a.col.max(b.col));
    let (r1, r2) = (a.row.min(b.row), a.row.max(b.row));
    let row_span = u64::from(r2) - u64::from(r1) + 1;
    if row_span > u64::from(MAX_LOOKUP_ROWS) {
        return CellVal::Error("#LIMIT!".into());
    }
    let target_col_num = match col_idx.checked_sub(1).and_then(|off| c1.checked_add(off)) {
        Some(c) if c <= c2 => c,
        _ => return CellVal::Error("#REF!".into()),
    };
    let (Ok(target_col), Ok(key_col)) = (
        unidock_model::column(target_col_num),
        unidock_model::column(c1),
    ) else {
        return CellVal::Error("#REF!".into());
    };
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

pub(super) fn eval_match(ctx: &EvalCtx<'_>, args: &[Expr]) -> CellVal {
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

pub(super) fn eval_index(ctx: &EvalCtx<'_>, args: &[Expr]) -> CellVal {
    if args.len() < 2 {
        return CellVal::Error("#VALUE!".into());
    }
    let Expr::Range(a, b) = &args[0] else {
        return CellVal::Error("#VALUE!".into());
    };
    let r_off = match to_positive_u32_index(&eval_expr(ctx, &args[1])) {
        Ok(v) => v,
        Err(e) => return e,
    };
    let c_off = match args.get(2) {
        Some(e) => match to_positive_u32_index(&eval_expr(ctx, e)) {
            Ok(v) => v,
            Err(err) => return err,
        },
        None => 1,
    };
    let (c1, c2) = (a.col.min(b.col), a.col.max(b.col));
    let (r1, r2) = (a.row.min(b.row), a.row.max(b.row));
    let (Some(target_row), Some(target_col)) = (
        r_off.checked_sub(1).and_then(|off| r1.checked_add(off)),
        c_off.checked_sub(1).and_then(|off| c1.checked_add(off)),
    ) else {
        return CellVal::Error("#REF!".into());
    };
    if target_row > r2 || target_col > c2 {
        return CellVal::Error("#REF!".into());
    }
    let Ok(col) = unidock_model::column(target_col) else {
        return CellVal::Error("#REF!".into());
    };
    ctx.get_cell(&format!("{col}{target_row}"))
}
