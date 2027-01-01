//! Strict wire decoding. Python escapes Unicode and may pad exponents, so
//! serializing a parsed Value again is not a byte-compatible duplicate check.
use serde::de::{Deserialize, Deserializer, Error, MapAccess, SeqAccess, Visitor};
use serde_json::Value;

pub(super) struct Response(pub Value);

impl<'de> Deserialize<'de> for Response {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        deserializer.deserialize_any(Decode)
    }
}

struct Decode;

impl<'de> Visitor<'de> for Decode {
    type Value = Response;

    fn expecting(&self, out: &mut std::fmt::Formatter) -> std::fmt::Result {
        out.write_str("a JSON value with strictly ordered object keys")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut source: A) -> Result<Response, A::Error> {
        let mut object = serde_json::Map::new();
        while let Some(key) = source.next_key::<String>()? {
            if object.keys().next_back().is_some_and(|last| last >= &key) {
                return Err(A::Error::custom("unordered or duplicate key"));
            }
            let item = if matches!(key.as_str(), "confidence" | "chromatic_ratio") {
                let raw = source.next_value::<&serde_json::value::RawValue>()?.get();
                if !unit_decimal(raw) {
                    return Err(A::Error::custom("observation fraction out of range"));
                }
                Value::Number(serde_json::from_str(raw).map_err(A::Error::custom)?)
            } else {
                source.next_value::<Response>()?.0
            };
            object.insert(key, item);
        }
        Ok(Response(Value::Object(object)))
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut source: A) -> Result<Response, A::Error> {
        let mut values = Vec::new();
        while let Some(value) = source.next_element::<Response>()? {
            values.push(value.0);
        }
        Ok(Response(Value::Array(values)))
    }

    fn visit_unit<E>(self) -> Result<Response, E> {
        Ok(Response(Value::Null))
    }

    fn visit_bool<E>(self, value: bool) -> Result<Response, E> {
        Ok(Response(value.into()))
    }

    fn visit_str<E>(self, value: &str) -> Result<Response, E> {
        Ok(Response(value.into()))
    }

    fn visit_u64<E>(self, value: u64) -> Result<Response, E> {
        Ok(Response(value.into()))
    }

    fn visit_i64<E>(self, value: i64) -> Result<Response, E> {
        Ok(Response(value.into()))
    }

    // Only transport an observation supplied by the engine. Its original
    // decimal spelling remains in the immutable response bytes.
    fn visit_f64<E: Error>(self, value: f64) -> Result<Response, E> {
        serde_json::Number::from_f64(value)
            .map(|n| Response(Value::Number(n)))
            .ok_or_else(|| E::custom("invalid observation number"))
    }
}

// RawValue already checked JSON syntax. Compare the significant decimal digits
// with 1 exactly, before a transport number can round down to the boundary.
fn unit_decimal(raw: &str) -> bool {
    let magnitude = raw.strip_prefix('-').unwrap_or(raw);
    let (mantissa, exponent) = magnitude.split_once(['e', 'E']).unwrap_or((magnitude, "0"));
    let Ok(exponent) = exponent.parse::<i32>() else {
        return false;
    };
    let point = mantissa.find('.').unwrap_or(mantissa.len());
    let mut digits = mantissa.bytes().filter(|b| *b != b'.').enumerate();
    let Some((index, first)) = digits.find(|(_, b)| *b != b'0') else {
        return true;
    };
    if raw.starts_with('-') || !first.is_ascii_digit() {
        return false;
    }
    let order = point as i64 + i64::from(exponent) - index as i64 - 1;
    order < 0 || (order == 0 && first == b'1' && digits.all(|(_, b)| b == b'0'))
}
