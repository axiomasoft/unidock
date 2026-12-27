//! ODF style parsing, local-name attribute lookup (zero allocation), and exact decimal validation.

use super::super::*;
use std::collections::HashMap;

#[derive(Default, Clone)]
pub(super) struct DataStyle {
    pub(super) display_factor: Option<String>,
}

#[derive(Default)]
pub(super) struct OdsStyles {
    pub(super) data_styles: HashMap<String, DataStyle>,
    pub(super) style_to_data: HashMap<String, String>,
    pub(super) hidden_tables: HashMap<String, bool>,
    pub(super) hidden_rows: HashMap<String, bool>,
    pub(super) hidden_cols: HashMap<String, bool>,
}

impl OdsStyles {
    pub(super) fn display_factor_for(&self, style_name: &str) -> Option<&str> {
        let ds_name = self.style_to_data.get(style_name)?;
        self.data_styles.get(ds_name)?.display_factor.as_deref()
    }

    pub(super) fn parse_xml(&mut self, bytes: &[u8]) -> Result<()> {
        let mut cur_data_name: Option<String> = None;
        let mut cur_style_name: Option<String> = None;
        let mut cur_family: Option<String> = None;
        walk(
            bytes,
            |_, tok, _| {
                match tok {
                    Token::Start(
                        "number-style" | "currency-style" | "percentage-style" | "date-style"
                        | "time-style",
                        a,
                    ) => {
                        if let Some(name) = attr_local(&a, "name") {
                            let name = name.to_owned();
                            self.data_styles.insert(name.clone(), DataStyle::default());
                            cur_data_name = Some(name);
                        }
                    }
                    Token::End(
                        "number-style" | "currency-style" | "percentage-style" | "date-style"
                        | "time-style",
                    ) => {
                        cur_data_name = None;
                    }
                    Token::Start("number", a) => {
                        if let Some(ds_name) = &cur_data_name
                            && let Some(factor) = attr_local(&a, "display-factor")
                            && is_valid_decimal_lexeme(factor)
                            && let Some(ds) = self.data_styles.get_mut(ds_name)
                        {
                            ds.display_factor = Some(factor.to_owned());
                        }
                    }
                    Token::Start("style", a) => {
                        if let Some(name) = attr_local(&a, "name") {
                            let name = name.to_owned();
                            let family = attr_local(&a, "family").unwrap_or("").to_owned();
                            if let Some(ds_name) = attr_local(&a, "data-style-name") {
                                self.style_to_data.insert(name.clone(), ds_name.to_owned());
                            }
                            cur_style_name = Some(name);
                            cur_family = Some(family);
                        }
                    }
                    Token::End("style") => {
                        cur_style_name = None;
                        cur_family = None;
                    }
                    Token::Start("table-properties", a) => {
                        if let Some(name) = &cur_style_name
                            && cur_family.as_deref() == Some("table")
                            && attr_local(&a, "display") == Some("false")
                        {
                            self.hidden_tables.insert(name.clone(), true);
                        }
                    }
                    Token::Start("table-row-properties", a) => {
                        if let Some(name) = &cur_style_name
                            && cur_family.as_deref() == Some("table-row")
                            && matches!(attr_local(&a, "visibility"), Some("collapse" | "filter"))
                        {
                            self.hidden_rows.insert(name.clone(), true);
                        }
                    }
                    Token::Start("table-column-properties", a) => {
                        if let Some(name) = &cur_style_name
                            && cur_family.as_deref() == Some("table-column")
                            && matches!(attr_local(&a, "visibility"), Some("collapse" | "filter"))
                        {
                            self.hidden_cols.insert(name.clone(), true);
                        }
                    }
                    _ => {}
                }
                Ok(())
            },
            None,
        )
    }
}

/// Looks up an XML attribute by local name without allocating a suffix `String`.
pub(super) fn attr_local<'a>(attrs: &'a Value, local: &str) -> Option<&'a str> {
    if let Some(v) = attrs.get(local).and_then(Value::as_str) {
        return Some(v);
    }
    let obj = attrs.as_object()?;
    for (k, v) in obj {
        if let Some(prefix) = k.strip_suffix(local)
            && (prefix.ends_with('}') || prefix.ends_with(':'))
        {
            return v.as_str();
        }
    }
    None
}

/// Validates an exact decimal lexeme strictly without passing through `f64`.
pub(crate) fn is_valid_decimal_lexeme(s: &str) -> bool {
    if s.is_empty() || s.len() > 256 {
        return false;
    }
    let body = s
        .strip_prefix('-')
        .or_else(|| s.strip_prefix('+'))
        .unwrap_or(s);
    if body.is_empty() {
        return false;
    }
    let (mantissa, exp) = match body.split_once(['e', 'E']) {
        Some((m, e)) => (m, Some(e)),
        None => (body, None),
    };
    let (int_p, frac_p) = match mantissa.split_once('.') {
        Some((i, f)) => (i, Some(f)),
        None => (mantissa, None),
    };
    let int_ok = int_p.bytes().all(|b| b.is_ascii_digit());
    let frac_ok = frac_p.is_none_or(|f| f.bytes().all(|b| b.is_ascii_digit()));
    let has_digit = !int_p.is_empty() || frac_p.is_some_and(|f| !f.is_empty());
    let exp_ok = exp.is_none_or(|e| {
        let eb = e
            .strip_prefix('-')
            .or_else(|| e.strip_prefix('+'))
            .unwrap_or(e);
        !eb.is_empty() && eb.bytes().all(|b| b.is_ascii_digit())
    });
    int_ok && frac_ok && has_digit && exp_ok
}
