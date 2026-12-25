//! Zero-unsafe ABNF finite-state parser for OOXML `numFmt` (`[MS-OE376] §3.8.30`).

use anyhow::{Result, ensure};
use unidock_model::Error;

const MAX_NUMFMT_LEN: usize = 1024;
const MAX_SECTIONS: usize = 4;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum NumFmtKind {
    General,
    Number {
        decimals: u8,
        thousands: bool,
        scientific: bool,
    },
    Percent {
        decimals: u8,
    },
    DateTime {
        has_date: bool,
        has_time: bool,
    },
    Currency {
        symbol: String,
        decimals: u8,
    },
    Fraction,
    Text,
    Custom,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NumFmtSpec {
    pub id: u32,
    pub code: String,
    pub kind: NumFmtKind,
    pub sections: u8,
}

impl NumFmtSpec {
    #[cfg_attr(not(feature = "office"), allow(dead_code))]
    pub fn is_date_or_time(&self) -> bool {
        matches!(self.kind, NumFmtKind::DateTime { .. })
    }
}

/// Standard ECMA-376 / MS-OE376 built-in format codes (`id < 164`).
pub fn builtin_numfmt(id: u32) -> Option<NumFmtSpec> {
    let (code, kind) = match id {
        0 => ("General", NumFmtKind::General),
        1 => (
            "0",
            NumFmtKind::Number {
                decimals: 0,
                thousands: false,
                scientific: false,
            },
        ),
        2 => (
            "0.00",
            NumFmtKind::Number {
                decimals: 2,
                thousands: false,
                scientific: false,
            },
        ),
        3 => (
            "#,##0",
            NumFmtKind::Number {
                decimals: 0,
                thousands: true,
                scientific: false,
            },
        ),
        4 => (
            "#,##0.00",
            NumFmtKind::Number {
                decimals: 2,
                thousands: true,
                scientific: false,
            },
        ),
        9 => ("0%", NumFmtKind::Percent { decimals: 0 }),
        10 => ("0.00%", NumFmtKind::Percent { decimals: 2 }),
        11 => (
            "0.00E+00",
            NumFmtKind::Number {
                decimals: 2,
                thousands: false,
                scientific: true,
            },
        ),
        12 => ("# ?/?", NumFmtKind::Fraction),
        13 => ("# ??/??", NumFmtKind::Fraction),
        14..=17 => (
            "m/d/yyyy",
            NumFmtKind::DateTime {
                has_date: true,
                has_time: false,
            },
        ),
        18..=21 | 45..=47 => (
            "h:mm:ss",
            NumFmtKind::DateTime {
                has_date: false,
                has_time: true,
            },
        ),
        22 => (
            "m/d/yyyy h:mm",
            NumFmtKind::DateTime {
                has_date: true,
                has_time: true,
            },
        ),
        37 | 38 => (
            "#,##0;(#,##0)",
            NumFmtKind::Number {
                decimals: 0,
                thousands: true,
                scientific: false,
            },
        ),
        39 | 40 => (
            "#,##0.00;(#,##0.00)",
            NumFmtKind::Number {
                decimals: 2,
                thousands: true,
                scientific: false,
            },
        ),
        48 => (
            "##0.0E+0",
            NumFmtKind::Number {
                decimals: 1,
                thousands: false,
                scientific: true,
            },
        ),
        49 => ("@", NumFmtKind::Text),
        _ => return None,
    };
    let sections = u8::try_from(code.bytes().filter(|&b| b == b';').count() + 1).unwrap_or(1);
    Some(NumFmtSpec {
        id,
        code: code.to_owned(),
        kind,
        sections,
    })
}

#[derive(Default)]
struct SectionScan {
    has_general: bool,
    has_digit_slot: bool,
    has_dot: bool,
    decimals: u8,
    thousands: bool,
    scientific: bool,
    percent: bool,
    fraction: bool,
    has_text: bool,
    has_date: bool,
    has_time: bool,
    currency: Option<String>,
    prev_digit: bool,
    after_dot: bool,
}

fn classify_bracket(inner: &str, st: &mut SectionScan) {
    if let Some(rest) = inner.strip_prefix('$') {
        let sym = rest.split('-').next().unwrap_or(rest);
        if !sym.is_empty() && st.currency.is_none() {
            st.currency = Some(sym.to_owned());
        }
        return;
    }
    let lower = inner.to_ascii_lowercase();
    if !lower.is_empty() && lower.bytes().all(|b| matches!(b, b'h' | b'm' | b's')) {
        st.has_time = true;
    }
}

fn scan_section(src: &str) -> Result<SectionScan> {
    let mut st = SectionScan::default();
    let mut chars = src.chars().peekable();
    while let Some(ch) = chars.next() {
        match ch {
            '"' => {
                let mut closed = false;
                for q in chars.by_ref() {
                    if q == '"' {
                        closed = true;
                        break;
                    }
                }
                ensure!(closed, Error::InvalidStyle);
                st.prev_digit = false;
            }
            '\\' | '_' | '*' => {
                let _ = chars.next();
                st.prev_digit = false;
            }
            '[' => {
                let mut inner = String::new();
                let mut closed = false;
                for b in chars.by_ref() {
                    if b == ']' {
                        closed = true;
                        break;
                    }
                    inner.push(b);
                }
                ensure!(closed, Error::InvalidStyle);
                classify_bracket(&inner, &mut st);
                st.prev_digit = false;
            }
            '@' => {
                st.has_text = true;
                st.prev_digit = false;
            }
            '%' => {
                st.percent = true;
                st.prev_digit = false;
            }
            '/' => {
                if st.has_digit_slot && !st.has_date {
                    st.fraction = true;
                }
                st.prev_digit = false;
            }
            '.' => {
                if st.has_digit_slot || matches!(chars.peek(), Some('0' | '#' | '?')) {
                    st.has_dot = true;
                    st.after_dot = true;
                }
                st.prev_digit = false;
            }
            ',' => {
                if st.prev_digit && matches!(chars.peek(), Some('0' | '#' | '?')) {
                    st.thousands = true;
                }
                st.prev_digit = false;
            }
            '0' | '#' | '?' => {
                st.has_digit_slot = true;
                if st.after_dot {
                    st.decimals = st.decimals.saturating_add(1);
                }
                st.prev_digit = true;
            }
            'E' | 'e' if st.has_digit_slot && matches!(chars.peek(), Some('+' | '-')) => {
                st.scientific = true;
                st.after_dot = false;
                let _ = chars.next();
                st.prev_digit = false;
            }
            'y' | 'Y' | 'd' | 'D' => {
                st.has_date = true;
                st.prev_digit = false;
            }
            'h' | 'H' | 's' | 'S' => {
                st.has_time = true;
                st.prev_digit = false;
            }
            'm' | 'M' => {
                if st.has_time {
                    st.has_time = true;
                } else {
                    st.has_date = true;
                }
                st.prev_digit = false;
            }
            'g' | 'G' => {
                let mut word = String::from(ch);
                for _ in 0..6 {
                    if let Some(&next) = chars.peek()
                        && next.is_ascii_alphabetic()
                    {
                        word.push(next);
                        chars.next();
                    } else {
                        break;
                    }
                }
                if word.eq_ignore_ascii_case("General") {
                    st.has_general = true;
                }
                st.prev_digit = false;
            }
            _ => {
                st.prev_digit = false;
            }
        }
    }
    Ok(st)
}

fn split_sections(code: &str) -> Result<Vec<&str>> {
    let mut out = Vec::new();
    let mut start = 0usize;
    let mut in_quote = false;
    let mut in_bracket = false;
    let mut escaped = false;
    for (idx, ch) in code.char_indices() {
        if escaped {
            escaped = false;
            continue;
        }
        if ch == '\\' && !in_quote {
            escaped = true;
            continue;
        }
        if ch == '"' && !in_bracket {
            in_quote = !in_quote;
            continue;
        }
        if ch == '[' && !in_quote {
            in_bracket = true;
            continue;
        }
        if ch == ']' && !in_quote && in_bracket {
            in_bracket = false;
            continue;
        }
        if ch == ';' && !in_quote && !in_bracket {
            out.push(&code[start..idx]);
            start = idx + 1;
            ensure!(out.len() < MAX_SECTIONS, Error::InvalidStyle);
        }
    }
    ensure!(!in_quote && !in_bracket, Error::InvalidStyle);
    out.push(&code[start..]);
    Ok(out)
}

/// Parses an OOXML format code string into a structured `NumFmtSpec`.
pub fn parse_numfmt(id: u32, code: &str) -> Result<NumFmtSpec> {
    ensure!(
        !code.is_empty() && code.len() <= MAX_NUMFMT_LEN,
        Error::Limit
    );
    let sections = split_sections(code)?;
    let first = scan_section(sections[0])?;
    let kind = if first.has_general && !first.has_digit_slot {
        NumFmtKind::General
    } else if first.has_date || first.has_time {
        NumFmtKind::DateTime {
            has_date: first.has_date,
            has_time: first.has_time,
        }
    } else if first.percent {
        NumFmtKind::Percent {
            decimals: first.decimals,
        }
    } else if let Some(symbol) = first.currency {
        NumFmtKind::Currency {
            symbol,
            decimals: first.decimals,
        }
    } else if first.fraction && !first.has_dot {
        NumFmtKind::Fraction
    } else if first.has_text && !first.has_digit_slot {
        NumFmtKind::Text
    } else if first.has_digit_slot {
        NumFmtKind::Number {
            decimals: first.decimals,
            thousands: first.thousands,
            scientific: first.scientific,
        }
    } else {
        NumFmtKind::Custom
    };
    Ok(NumFmtSpec {
        id,
        code: code.to_owned(),
        kind,
        sections: sections.len() as u8,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_abnf_sections_brackets_and_escapes() -> Result<()> {
        let cur = parse_numfmt(164, r#"#,##0.00" ; "[$$-409];(#,##0.00);"-";@"#)?;
        assert_eq!(cur.sections, 4);
        assert_eq!(
            cur.kind,
            NumFmtKind::Currency {
                symbol: "$".into(),
                decimals: 2
            }
        );
        let pct = parse_numfmt(165, "0.000%")?;
        assert_eq!(pct.kind, NumFmtKind::Percent { decimals: 3 });
        let dt = parse_numfmt(166, "yyyy-mm-dd hh:mm:ss")?;
        assert_eq!(
            dt.kind,
            NumFmtKind::DateTime {
                has_date: true,
                has_time: true
            }
        );
        let sci = parse_numfmt(167, "0.00E+00")?;
        assert_eq!(
            sci.kind,
            NumFmtKind::Number {
                decimals: 2,
                thousands: false,
                scientific: true
            }
        );
        let elapsed = parse_numfmt(168, "[h]:mm:ss")?;
        assert!(elapsed.is_date_or_time());
        let txt = parse_numfmt(169, "@")?;
        assert_eq!(txt.kind, NumFmtKind::Text);
        assert!(parse_numfmt(170, "\"unterminated").is_err());
        assert!(parse_numfmt(171, "0;0;0;0;0").is_err());
        Ok(())
    }

    #[test]
    fn resolves_builtin_ids() {
        assert_eq!(builtin_numfmt(0).unwrap().kind, NumFmtKind::General);
        assert!(builtin_numfmt(14).unwrap().is_date_or_time());
        assert_eq!(
            builtin_numfmt(10).unwrap().kind,
            NumFmtKind::Percent { decimals: 2 }
        );
        assert!(builtin_numfmt(164).is_none());
    }
}
