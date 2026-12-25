//! Pure finite-state technical search projection: UTS #39 confusable key folding,
//! structured code token extraction, and exact decimal SI unit/range normalization.
//! Zero regex, zero floating-point arithmetic, zero domain lexemes.
use crate::numbers::{ExtractedNumber, extract_numbers};
use std::collections::BTreeSet;
use unidock_model::normalize_nfc;

/// Structured SI representation matching `fs.srch_number_si_ext`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SiNumber {
    pub si_dimension: &'static str,
    pub si_value: String,
    pub si_range_low: String,
    pub si_range_high: String,
    pub si_scale_factor: String,
    pub dim_tuple_si: Option<Vec<String>>,
}

fn is_dash(c: char) -> bool {
    matches!(c, '-' | '\u{2010}'..='\u{2015}' | '\u{2212}')
}

fn is_space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{00a0}' | '\u{202f}')
}

fn fold_homoglyph_char(c: char) -> char {
    match c {
        // Cyrillic -> Latin UTS #39 visual skeletons (lowercase)
        'а' | 'А' => 'a',
        'в' | 'В' => 'b',
        'е' | 'Е' | 'ё' | 'Ё' => 'e',
        'к' | 'К' => 'k',
        'м' | 'М' => 'm',
        'н' | 'Н' => 'h',
        'о' | 'О' => 'o',
        'р' | 'Р' => 'p',
        'с' | 'С' => 'c',
        'т' | 'Т' => 't',
        'у' | 'У' => 'y',
        'х' | 'Х' => 'x',
        '×' => 'x',
        other => other,
    }
}

/// Fold text to a deterministic UTS #39 confusable key:
/// NFC -> normalized dashes/spaces -> lowercase -> contextual `О/о/O/o`->`0` next to digits
/// -> Cyrillic/Latin skeleton mapping.
pub fn confusable_key(input: &str) -> String {
    let nfc = normalize_nfc(input);
    let mut chars: Vec<char> = Vec::with_capacity(nfc.len());
    let mut prev_space = false;
    for ch in nfc.chars() {
        let mapped = if is_dash(ch) {
            '-'
        } else if is_space(ch) {
            if prev_space {
                continue;
            }
            prev_space = true;
            ' '
        } else {
            prev_space = false;
            ch
        };
        for lc in mapped.to_lowercase() {
            chars.push(fold_homoglyph_char(lc));
        }
    }
    // Contextual digit-homoglyph pass: 'o' adjacent to digits or inside digit runs (e.g. "6oo" -> "600").
    let n = chars.len();
    for i in 0..n {
        if chars[i] == 'o' {
            let mut left_digit = false;
            let mut l = i;
            while l > 0 {
                l -= 1;
                if chars[l] == 'o' {
                    continue;
                }
                left_digit = chars[l].is_ascii_digit();
                break;
            }
            let mut right_digit = false;
            let mut r = i + 1;
            while r < n {
                if chars[r] == 'o' {
                    r += 1;
                    continue;
                }
                right_digit = chars[r].is_ascii_digit();
                break;
            }
            if left_digit || right_digit {
                chars[i] = '0';
            }
        }
    }
    chars.into_iter().collect::<String>().trim().to_owned()
}

/// Extract structured alphanumeric code tokens (e.g. `ABC-01-01-001-01`) using a pure FSM.
/// Tokens must have length `3..=64`, contain at least one digit, and at least one separator
/// or mixed letter+digit transition.
pub fn extract_code_tokens(input: &str) -> Vec<String> {
    let key = confusable_key(input);
    let chars: Vec<char> = key.chars().collect();
    let mut tokens = BTreeSet::new();
    let mut i = 0;

    let is_code_char = |c: char| c.is_alphanumeric() || matches!(c, '-' | '.' | '/' | '_');
    let is_sep = |c: char| matches!(c, '-' | '.' | '/' | '_');

    while i < chars.len() {
        if !chars[i].is_alphanumeric() {
            i += 1;
            continue;
        }
        let start = i;
        while i < chars.len() && is_code_char(chars[i]) {
            i += 1;
        }
        let mut end = i;
        while end > start && is_sep(chars[end - 1]) {
            end -= 1;
        }
        let slice = &chars[start..end];
        if slice.len() < 3 || slice.len() > 64 {
            continue;
        }
        let has_digit = slice.iter().any(|c| c.is_ascii_digit());
        let has_alpha = slice.iter().any(|c| c.is_alphabetic());
        let has_sep = slice.iter().any(|c| is_sep(*c));
        if has_digit && (has_sep || has_alpha) {
            let tok: String = slice.iter().collect();
            tokens.insert(tok);
        }
    }
    tokens.into_iter().collect()
}

/// Normalize a decimal string by multiplying by `10^shift` purely with digit manipulation.
/// Positive `shift` shifts decimal point right (e.g. `scale_pow10("1.2", 3)` -> `"1200"`).
/// Negative `shift` shifts decimal point left (e.g. `scale_pow10("1200", -3)` -> `"1.2"`).
pub fn scale_pow10(dec: &str, shift: i32) -> String {
    let (neg, body) = match dec.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, dec),
    };
    let (int_part, frac_part) = match body.split_once('.') {
        Some((i, f)) => (i, f),
        None => (body, ""),
    };
    let mut digits = String::with_capacity(int_part.len() + frac_part.len());
    digits.push_str(int_part);
    digits.push_str(frac_part);
    if digits.bytes().all(|b| b == b'0') {
        return "0".to_owned();
    }
    let dec_pos = int_part.len() as i32 + shift;
    let out_body = if dec_pos <= 0 {
        let zeros = "0".repeat((-dec_pos) as usize);
        let frac = format!("{zeros}{digits}");
        let trimmed = frac.trim_end_matches('0');
        if trimmed.is_empty() {
            "0".to_owned()
        } else {
            format!("0.{trimmed}")
        }
    } else if dec_pos as usize >= digits.len() {
        let zeros = "0".repeat(dec_pos as usize - digits.len());
        let combined = format!("{digits}{zeros}");
        let trimmed = combined.trim_start_matches('0');
        if trimmed.is_empty() {
            "0".to_owned()
        } else {
            trimmed.to_owned()
        }
    } else {
        let idx = dec_pos as usize;
        let i_raw = digits[..idx].trim_start_matches('0');
        let i_final = if i_raw.is_empty() { "0" } else { i_raw };
        let f_final = digits[idx..].trim_end_matches('0');
        if f_final.is_empty() {
            i_final.to_owned()
        } else {
            format!("{i_final}.{f_final}")
        }
    };
    if neg && out_body != "0" {
        format!("-{out_body}")
    } else {
        out_body
    }
}

fn split_dec(s: &str) -> (bool, &str, &str) {
    let (neg, body) = match s.strip_prefix('-') {
        Some(r) => (true, r),
        None => (false, s),
    };
    let (i, f) = body.split_once('.').unwrap_or((body, ""));
    let i_trim = i.trim_start_matches('0');
    let f_trim = f.trim_end_matches('0');
    let is_zero = i_trim.is_empty() && f_trim.is_empty();
    (
        neg && !is_zero,
        if i_trim.is_empty() { "0" } else { i_trim },
        f_trim,
    )
}

/// Compare two canonical decimal strings exactly using integer/fraction alignment (no floats).
fn cmp_decimal(a: &str, b: &str) -> std::cmp::Ordering {
    let (an, ai, af) = split_dec(a);
    let (bn, bi, bf) = split_dec(b);
    match (an, bn) {
        (true, false) => return std::cmp::Ordering::Less,
        (false, true) => return std::cmp::Ordering::Greater,
        _ => {}
    }
    let mag_ord = ai
        .len()
        .cmp(&bi.len())
        .then_with(|| ai.cmp(bi))
        .then_with(|| {
            let max_f = af.len().max(bf.len());
            let mut ord = std::cmp::Ordering::Equal;
            for k in 0..max_f {
                let ab = af.as_bytes().get(k).copied().unwrap_or(b'0');
                let bb = bf.as_bytes().get(k).copied().unwrap_or(b'0');
                ord = ab.cmp(&bb);
                if ord != std::cmp::Ordering::Equal {
                    break;
                }
            }
            ord
        });
    if an { mag_ord.reverse() } else { mag_ord }
}

/// Compute exact arithmetic midpoint `(low + high) / 2` for non-negative canonical decimals.
/// Falls back to `low` if either operand is negative.
fn decimal_midpoint(low: &str, high: &str) -> String {
    if low.starts_with('-') || high.starts_with('-') {
        return low.to_owned();
    }
    let (li, lf) = low.split_once('.').unwrap_or((low, ""));
    let (hi, hf) = high.split_once('.').unwrap_or((high, ""));
    let frac_scale = lf.len().max(hf.len());
    let to_u128 = |i: &str, f: &str| -> Option<u128> {
        let mut s = String::with_capacity(i.len() + frac_scale);
        s.push_str(i);
        s.push_str(f);
        for _ in f.len()..frac_scale {
            s.push('0');
        }
        s.parse::<u128>().ok()
    };
    let (Some(lv), Some(hv)) = (to_u128(li, lf), to_u128(hi, hf)) else {
        return low.to_owned();
    };
    let sum = match lv.checked_add(hv) {
        Some(v) => v,
        None => return low.to_owned(),
    };
    // Multiply by 5 and shift left by (frac_scale + 1) to divide by 2 exactly.
    let (half, rem) = (sum / 2, sum % 2);
    if rem == 0 {
        scale_pow10(&half.to_string(), -(frac_scale as i32))
    } else if let Some(scaled) = half.checked_mul(10).and_then(|v| v.checked_add(5)) {
        scale_pow10(&scaled.to_string(), -((frac_scale + 1) as i32))
    } else {
        scale_pow10(&half.to_string(), -(frac_scale as i32))
    }
}

/// Map a unit lexeme to `(si_dimension, power_of_10_shift, scale_factor_str)`.
fn map_si_unit(unit: Option<&str>) -> (&'static str, i32, &'static str) {
    let Some(raw) = unit else {
        return ("dimensionless", 0, "1");
    };
    let u = normalize_nfc(raw).to_lowercase();
    match u.as_str() {
        "мм" | "mm" => ("length", -3, "0.001"),
        "см" | "cm" => ("length", -2, "0.01"),
        "дм" | "dm" => ("length", -1, "0.1"),
        "м" | "m" => ("length", 0, "1"),
        "км" | "km" => ("length", 3, "1000"),
        "мм²" | "mm2" | "мм2" => ("area", -6, "0.000001"),
        "см²" | "cm2" | "см2" => ("area", -4, "0.0001"),
        "м²" | "m2" | "м2" => ("area", 0, "1"),
        "мм³" | "mm3" | "мм3" => ("volume", -9, "0.000000001"),
        "см³" | "cm3" | "см3" => ("volume", -6, "0.000001"),
        "л" | "l" => ("volume", -3, "0.001"),
        "м³" | "m3" | "м3" => ("volume", 0, "1"),
        "мг" | "mg" => ("mass", -6, "0.000001"),
        "г" | "g" => ("mass", -3, "0.001"),
        "кг" | "kg" => ("mass", 0, "1"),
        "т" | "t" => ("mass", 3, "1000"),
        "мс" | "ms" => ("time", -3, "0.001"),
        "с" | "s" | "сек" => ("time", 0, "1"),
        "вт" | "w" => ("power", 0, "1"),
        "квт" | "kw" => ("power", 3, "1000"),
        "мвт" | "mw" => ("power", 6, "1000000"),
        "мв" | "mv" => ("voltage", -3, "0.001"),
        "в" | "v" => ("voltage", 0, "1"),
        "кв" | "kv" => ("voltage", 3, "1000"),
        "ма" | "ma" => ("current", -3, "0.001"),
        "а" | "a" => ("current", 0, "1"),
        "па" | "pa" => ("pressure", 0, "1"),
        "кпа" | "kpa" => ("pressure", 3, "1000"),
        "мпа" | "mpa" => ("pressure", 6, "1000000"),
        "°c" | "c" => ("temperature", 0, "1"),
        _ => ("dimensionless", 0, "1"),
    }
}

/// Detect explicit numeric ranges like `1,0..1,5 м` or `1.0-1.5 м` in `text`.
/// Returns `(low_raw_norm, high_raw_norm, dimension, shift, scale_factor)`.
pub fn extract_si_ranges(text: &str) -> Vec<(String, String, &'static str, i32, &'static str)> {
    let key = confusable_key(text);
    let chars: Vec<char> = key.chars().collect();
    let mut out = Vec::new();
    let mut i = 0;

    let read_num = |idx: &mut usize| -> Option<String> {
        let start = *idx;
        if *idx < chars.len() && chars[*idx] == '-' {
            *idx += 1;
        }
        let dstart = *idx;
        while *idx < chars.len() && chars[*idx].is_ascii_digit() {
            *idx += 1;
        }
        if *idx == dstart {
            *idx = start;
            return None;
        }
        if *idx + 1 < chars.len()
            && matches!(chars[*idx], ',' | '.')
            && chars[*idx + 1].is_ascii_digit()
        {
            *idx += 1;
            while *idx < chars.len() && chars[*idx].is_ascii_digit() {
                *idx += 1;
            }
        }
        let raw: String = chars[start..*idx].iter().collect();
        Some(raw.replace(',', "."))
    };

    while i < chars.len() {
        let save = i;
        let Some(first) = read_num(&mut i) else {
            i = save + 1;
            continue;
        };
        let mut sep = i;
        while sep < chars.len() && chars[sep] == ' ' {
            sep += 1;
        }
        let is_range_sep = if sep + 1 < chars.len() && chars[sep] == '.' && chars[sep + 1] == '.' {
            sep += 2;
            true
        } else if sep < chars.len() && chars[sep] == '-' {
            sep += 1;
            true
        } else {
            false
        };
        if !is_range_sep {
            continue;
        }
        while sep < chars.len() && chars[sep] == ' ' {
            sep += 1;
        }
        let Some(second) = read_num(&mut sep) else {
            continue;
        };
        let mut u_idx = sep;
        while u_idx < chars.len() && chars[u_idx] == ' ' {
            u_idx += 1;
        }
        let u_start = u_idx;
        while u_idx < chars.len()
            && (chars[u_idx].is_alphabetic() || matches!(chars[u_idx], '²' | '³' | '°'))
        {
            u_idx += 1;
        }
        let unit: Option<String> = if u_idx > u_start {
            Some(chars[u_start..u_idx].iter().collect())
        } else {
            None
        };
        let (dim, shift, scale) = map_si_unit(unit.as_deref());
        let a = scale_pow10(&first, shift);
        let b = scale_pow10(&second, shift);
        let (low, high) = if cmp_decimal(&a, &b) == std::cmp::Ordering::Greater {
            (b, a)
        } else {
            (a, b)
        };
        out.push((low, high, dim, shift, scale));
        i = u_idx;
    }
    out
}

/// Extract numbers paired 1-to-1 with exact decimal SI metadata (matching `srch_number_si_ext`).
pub fn extract_numbers_with_si(text: &str) -> Vec<(ExtractedNumber, SiNumber)> {
    // Normalize confusable digit runs (e.g. `6ОО×400 мм`) for scanning.
    let folded = confusable_key(text);
    let mut nums = extract_numbers(text);
    if nums.is_empty() && folded.chars().any(|c| c.is_ascii_digit()) {
        nums = extract_numbers(&folded);
    } else {
        // Also capture dimension tuples whose digits used homoglyphs like `6ОО×400`.
        let extra = extract_numbers(&folded);
        for item in extra {
            if item.dimension_group.is_some()
                && !nums
                    .iter()
                    .any(|n| n.value == item.value && n.unit == item.unit)
            {
                nums.push(item);
            }
        }
    }

    let ranges = extract_si_ranges(text);
    // Pre-compute SI dimension tuples by `dimension_group`.
    let mut dim_groups: std::collections::BTreeMap<i32, Vec<String>> =
        std::collections::BTreeMap::new();
    for n in &nums {
        if let Some(gid) = n.dimension_group {
            let (_, shift, _) = map_si_unit(n.unit.as_deref());
            dim_groups
                .entry(gid)
                .or_default()
                .push(scale_pow10(&n.value, shift));
        }
    }

    // Consume detected ranges for matching `(low, high)` bounds in order.
    let mut out = Vec::with_capacity(nums.len());
    for num in nums {
        let (dim, shift, scale) = map_si_unit(num.unit.as_deref());
        let si_val = scale_pow10(&num.value, shift);
        let matched_range = ranges.iter().find(|(rl, rh, rdim, rshift, _)| {
            let candidate_si = if dim == "dimensionless" {
                scale_pow10(&num.value, *rshift)
            } else if *rdim == dim {
                si_val.clone()
            } else {
                return false;
            };
            cmp_decimal(&candidate_si, rl) == std::cmp::Ordering::Equal
                || cmp_decimal(&candidate_si, rh) == std::cmp::Ordering::Equal
        });
        let (final_dim, final_scale, si_value, si_low, si_high) =
            if let Some((rl, rh, rdim, _, rscale)) = matched_range {
                (
                    *rdim,
                    *rscale,
                    decimal_midpoint(rl, rh),
                    rl.clone(),
                    rh.clone(),
                )
            } else {
                (dim, scale, si_val.clone(), si_val.clone(), si_val)
            };
        let dim_tuple_si = num.dimension_group.and_then(|gid| {
            dim_groups
                .get(&gid)
                .filter(|v| (2..=6).contains(&v.len()))
                .cloned()
        });
        out.push((
            num,
            SiNumber {
                si_dimension: final_dim,
                si_value,
                si_range_low: si_low,
                si_range_high: si_high,
                si_scale_factor: final_scale.to_owned(),
                dim_tuple_si,
            },
        ));
    }
    out
}

#[cfg(test)]
#[path = "search_tech_tests.rs"]
mod tests;
