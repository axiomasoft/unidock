//! Pure extraction and normalization of NUMERIC values from Russian/international text & dimensions.

const MAX_NUMBER_SCAN_CHARS: usize = 65_536;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExtractedNumber {
    pub raw_lexeme: String,
    /// Normalized decimal string accepted directly by PostgreSQL `numeric` cast (e.g. "1200.50").
    pub value: String,
    pub unit: Option<String>,
    pub dimension_group: Option<i32>,
}

fn is_thousand_space(c: char) -> bool {
    matches!(c, ' ' | '\u{00a0}' | '\u{202f}')
}

fn is_dim_sep(c: char) -> bool {
    matches!(c, '×' | 'x' | 'X' | 'х' | 'Х' | '*')
}

fn normalize_token(raw: &str) -> Option<String> {
    let cleaned: String = raw.chars().filter(|c| !is_thousand_space(*c)).collect();
    if cleaned.is_empty() || cleaned.len() > 64 {
        return None;
    }
    let negative = cleaned.starts_with('-');
    let body = cleaned.strip_prefix('-').unwrap_or(&cleaned);
    if body.is_empty()
        || !body
            .chars()
            .all(|c| c.is_ascii_digit() || c == ',' || c == '.')
    {
        return None;
    }
    let commas = body.matches(',').count();
    let dots = body.matches('.').count();
    let normalized_body = match (commas, dots) {
        (0, 0) => body.to_owned(),
        (1, 0) => body.replace(',', "."),
        (0, 1) => body.to_owned(),
        (1, 1) => {
            let last_comma = body.rfind(',').unwrap();
            let last_dot = body.rfind('.').unwrap();
            if last_comma > last_dot {
                body.replace('.', "").replace(',', ".")
            } else {
                body.replace(',', "")
            }
        }
        _ => return None,
    };
    let (int_part, frac_part) = match normalized_body.split_once('.') {
        Some((i, f)) => {
            if i.is_empty() || f.is_empty() || !f.chars().all(|c| c.is_ascii_digit()) {
                return None;
            }
            (i, Some(f))
        }
        None => (normalized_body.as_str(), None),
    };
    if int_part.is_empty() || !int_part.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let trimmed_int = int_part.trim_start_matches('0');
    let final_int = if trimmed_int.is_empty() {
        "0"
    } else {
        trimmed_int
    };
    let mut out = String::new();
    if negative && (final_int != "0" || frac_part.is_some_and(|f| f.bytes().any(|b| b != b'0'))) {
        out.push('-');
    }
    out.push_str(final_int);
    if let Some(f) = frac_part {
        out.push('.');
        out.push_str(f);
    }
    Some(out)
}

fn read_number_span(chars: &[char], start: usize) -> Option<(usize, String, String)> {
    let mut i = start;
    if i < chars.len() && chars[i] == '-' && i + 1 < chars.len() && chars[i + 1].is_ascii_digit() {
        i += 1;
    }
    if i >= chars.len() || !chars[i].is_ascii_digit() {
        return None;
    }
    let mut end = i;
    while end < chars.len() && chars[end].is_ascii_digit() {
        end += 1;
    }
    loop {
        if end < chars.len() && is_thousand_space(chars[end]) {
            let mut j = end + 1;
            let mut digits = 0;
            while j < chars.len() && chars[j].is_ascii_digit() {
                digits += 1;
                j += 1;
            }
            if digits == 3 && (j >= chars.len() || !chars[j].is_ascii_digit()) {
                end = j;
                continue;
            }
        }
        break;
    }
    if end + 1 < chars.len() && matches!(chars[end], ',' | '.') && chars[end + 1].is_ascii_digit() {
        end += 1;
        while end < chars.len() && chars[end].is_ascii_digit() {
            end += 1;
        }
    }
    if start > 0 && chars[start - 1].is_alphanumeric() && !is_dim_sep(chars[start - 1]) {
        return None;
    }
    if end < chars.len() && chars[end].is_alphanumeric() && !is_dim_sep(chars[end]) {
        return None;
    }
    let raw: String = chars[start..end].iter().collect();
    if raw.chars().count() > 128 {
        return None;
    }
    let norm = normalize_token(&raw)?;
    Some((end, raw, norm))
}

fn read_unit(chars: &[char], start: usize) -> Option<String> {
    let mut i = start;
    while i < chars.len() && is_thousand_space(chars[i]) {
        i += 1;
    }
    if i >= chars.len() {
        return None;
    }
    let mut j = i;
    while j < chars.len()
        && (chars[j].is_alphabetic() || matches!(chars[j], '²' | '³' | '%' | '°' | '₽' | '/'))
    {
        j += 1;
    }
    if j == i || j - i > 16 {
        return None;
    }
    Some(chars[i..j].iter().collect())
}

/// Extracts Russian/international numbers and dimension tuples (`600×400`, `1 200,50`).
pub fn extract_numbers(text: &str) -> Vec<ExtractedNumber> {
    let mut chars: Vec<char> = Vec::new();
    let max_chars = text.len().min(MAX_NUMBER_SCAN_CHARS);
    if chars.try_reserve(max_chars).is_err() {
        return Vec::new();
    }
    chars.extend(text.chars().take(MAX_NUMBER_SCAN_CHARS));
    let mut out = Vec::new();
    let mut i = 0;
    let mut next_dim_group = 1i32;

    while i < chars.len() {
        let Some((mut end, raw, val)) = read_number_span(&chars, i) else {
            i += 1;
            continue;
        };
        let mut group = vec![(raw, val)];
        let mut probe = end;
        loop {
            let mut k = probe;
            while k < chars.len() && is_thousand_space(chars[k]) {
                k += 1;
            }
            if k < chars.len() && is_dim_sep(chars[k]) {
                k += 1;
                while k < chars.len() && is_thousand_space(chars[k]) {
                    k += 1;
                }
                if let Some((nend, nraw, nval)) = read_number_span(&chars, k) {
                    group.push((nraw, nval));
                    end = nend;
                    probe = nend;
                    continue;
                }
            }
            break;
        }
        let unit = read_unit(&chars, end);
        if group.len() > 1 {
            let gid = next_dim_group;
            next_dim_group += 1;
            for (g_raw, g_val) in group {
                out.push(ExtractedNumber {
                    raw_lexeme: g_raw,
                    value: g_val,
                    unit: unit.clone(),
                    dimension_group: Some(gid),
                });
            }
        } else {
            let (g_raw, g_val) = group.into_iter().next().unwrap();
            out.push(ExtractedNumber {
                raw_lexeme: g_raw,
                value: g_val,
                unit,
                dimension_group: None,
            });
        }
        i = end;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_russian_decimals_spaces_and_dimensions() {
        let items = extract_numbers("Цена 1 200,50 руб. Размер 600×400 мм, итог 600,00");
        let vals: Vec<&str> = items.iter().map(|n| n.value.as_str()).collect();
        assert_eq!(vals, vec!["1200.50", "600", "400", "600.00"]);
        assert_eq!(items[0].unit.as_deref(), Some("руб"));
        assert_eq!(items[1].dimension_group, Some(1));
        assert_eq!(items[2].dimension_group, Some(1));
        assert_eq!(items[3].dimension_group, None);
    }

    #[test]
    fn parses_nbsp_and_dot_decimals() {
        let items = extract_numbers("2\u{00a0}500,75 кг; 12.34; 600x400*200");
        let vals: Vec<&str> = items.iter().map(|n| n.value.as_str()).collect();
        assert_eq!(vals, vec!["2500.75", "12.34", "600", "400", "200"]);
        assert_eq!(items[2].dimension_group, items[4].dimension_group);
    }
}

#[cfg(kani)]
mod kani_proofs {
    use super::*;

    #[kani::proof]
    fn verify_normalize_token_no_panic() {
        let len: usize = kani::any();
        kani::assume(len <= 8);
        let mut buf = String::new();
        for _ in 0..len {
            let b: u8 = kani::any();
            kani::assume(b.is_ascii());
            buf.push(b as char);
        }
        let _ = normalize_token(&buf);
    }
}
