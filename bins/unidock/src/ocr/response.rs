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
            object.insert(key, source.next_value::<Response>()?.0);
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
