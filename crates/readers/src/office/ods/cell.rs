//! ODS pending cell model and canonical JSON cell builder.

use super::super::*;
use super::styles::{attr_local, is_valid_decimal_lexeme};
use unidock_model::Error;

#[derive(Clone)]
pub(super) struct PendingCell {
    pub(super) value_type: Option<String>,
    pub(super) raw_value: Option<String>,
    pub(super) string_attr: Option<String>,
    pub(super) formula: Option<String>,
    pub(super) style_name: Option<String>,
    pub(super) text_paras: Vec<String>,
    pub(super) cur_para: Option<String>,
    pub(super) repeat: u32,
    pub(super) col_span: u32,
    pub(super) row_span: u32,
    pub(super) covered: bool,
    pub(super) raw_span: (usize, usize),
}

impl PendingCell {
    pub(super) fn from_attrs(a: &Value, covered: bool) -> Result<Self> {
        let repeat = attr_local(a, "number-columns-repeated")
            .map(str::parse::<u32>)
            .transpose()?
            .unwrap_or(1);
        ensure!(repeat > 0, Error::Ambiguous);
        let col_span = attr_local(a, "number-columns-spanned")
            .map(str::parse::<u32>)
            .transpose()?
            .unwrap_or(1)
            .max(1);
        let row_span = attr_local(a, "number-rows-spanned")
            .map(str::parse::<u32>)
            .transpose()?
            .unwrap_or(1)
            .max(1);
        let value_type = attr_local(a, "value-type").map(str::to_owned);
        let raw_value = match value_type.as_deref() {
            Some("date") => attr_local(a, "date-value"),
            Some("time") => attr_local(a, "time-value"),
            Some("boolean") => attr_local(a, "boolean-value"),
            _ => attr_local(a, "value"),
        }
        .map(str::to_owned);
        let string_attr = attr_local(a, "string-value").map(str::to_owned);
        let formula = attr_local(a, "formula").map(str::to_owned);
        let style_name = attr_local(a, "style-name").map(str::to_owned);
        Ok(Self {
            value_type,
            raw_value,
            string_attr,
            formula,
            style_name,
            text_paras: Vec::new(),
            cur_para: None,
            repeat,
            col_span,
            row_span,
            covered,
            raw_span: (0, 0),
        })
    }

    pub(super) fn is_empty(&self) -> bool {
        self.value_type.is_none()
            && self.raw_value.is_none()
            && self.string_attr.is_none()
            && self.formula.is_none()
            && self.text_paras.is_empty()
            && self.col_span == 1
            && self.row_span == 1
            && !self.covered
    }

    pub(super) fn build_cell(
        &self,
        addr: &str,
        sheet_vis: &str,
        row_hidden: bool,
        col_hidden: bool,
        merge_origin: Option<String>,
    ) -> (Value, Option<String>) {
        let joined_text = if !self.text_paras.is_empty() {
            Some(self.text_paras.join("\n"))
        } else {
            None
        };
        let (kind, cache, str_out) = match self.value_type.as_deref() {
            Some("float" | "currency" | "percentage") => match &self.raw_value {
                Some(v) if is_valid_decimal_lexeme(v) => {
                    ("n", json!({"state": "present", "lexeme": v}), None)
                }
                Some(v) if !v.is_empty() => ("n", json!({"state": "invalid", "lexeme": v}), None),
                _ => ("n", json!({"state": "absent"}), None),
            },
            Some("date" | "time") => match &self.raw_value {
                Some(v) if !v.is_empty() => ("d", json!({"state": "present", "lexeme": v}), None),
                _ => ("d", json!({"state": "absent"}), None),
            },
            Some("boolean") => match self.raw_value.as_deref() {
                Some("true" | "1") => ("b", json!({"state": "present", "lexeme": "1"}), None),
                Some("false" | "0") => ("b", json!({"state": "present", "lexeme": "0"}), None),
                Some(v) if !v.is_empty() => ("b", json!({"state": "invalid", "lexeme": v}), None),
                _ => ("b", json!({"state": "absent"}), None),
            },
            Some("string") => {
                let text = self.string_attr.clone().or(joined_text);
                match text {
                    Some(s) if s.is_empty() => ("str", json!({"state": "empty_string"}), Some(s)),
                    Some(s) => ("str", json!({"state": "present", "lexeme": s}), Some(s)),
                    None => ("str", json!({"state": "absent"}), None),
                }
            }
            Some(other) => match self.raw_value.as_deref().or(joined_text.as_deref()) {
                Some(s) if !s.is_empty() => (
                    other,
                    json!({"state": "present", "lexeme": s}),
                    Some(s.to_owned()),
                ),
                _ => (other, json!({"state": "absent"}), None),
            },
            None => match joined_text {
                Some(s) if !s.is_empty() => {
                    ("str", json!({"state": "present", "lexeme": s}), Some(s))
                }
                Some(_) => ("str", json!({"state": "empty_string"}), None),
                None => ("n", json!({"state": "absent"}), None),
            },
        };
        let formula = self.formula.as_ref().map(|src| {
            json!({
                "source": src,
                "attributes": {"syntax": "openformula"}
            })
        });
        let cell = json!({
            "v": 1,
            "cell": addr,
            "type": kind,
            "style": Value::Null,
            "formula": formula,
            "cache": cache,
            "raw_ref": addr,
            "visibility": {
                "sheet": sheet_vis,
                "row": row_hidden,
                "col": col_hidden,
            },
            "master_cell": Value::Null,
            "master_anchor": Value::Null,
            "sst_index": Value::Null,
            "merge_origin": merge_origin,
        });
        (cell, str_out)
    }
}
