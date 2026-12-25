//! Forward-compatible JSON structures preserving unknown future fields via `#[serde(flatten)]`.
//! Strict D18 v1 wire contracts (`HostCommand`, `Address`, `HostRead`) stay unchanged.
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExtensibleObservation {
    pub v: u8,
    pub layer: String,
    pub state: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text: Option<String>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExtensibleMetadata {
    pub schema: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source: Option<String>,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn preserves_unknown_future_fields_round_trip() {
        let input = json!({
            "v": 2,
            "layer": "ocr",
            "state": "present",
            "text": "600,00",
            "future_confidence_vector": [0.91, 0.99],
            "future_role": "cell"
        });
        let parsed: ExtensibleObservation = serde_json::from_value(input.clone()).unwrap();
        assert_eq!(parsed.v, 2);
        assert_eq!(parsed.extra.len(), 2);
        assert_eq!(serde_json::to_value(parsed).unwrap(), input);

        let meta_input = json!({
            "schema": "reference-snapshot/1",
            "source": "agy",
            "cohort": "validation",
            "custom_tag": "x"
        });
        let meta: ExtensibleMetadata = serde_json::from_value(meta_input.clone()).unwrap();
        assert_eq!(meta.extra["cohort"], json!("validation"));
        assert_eq!(serde_json::to_value(meta).unwrap(), meta_input);
    }
}
