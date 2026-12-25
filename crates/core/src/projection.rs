//! Pure windowing, Russian number extraction, overlapping search chunk projector,
//! and `active-projection/1` multi-layer resolver.
//! Zero SQL or I/O — testable directly in unit tests.
mod active;
use crate::search_tech;
pub use active::*;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use unidock_model::{Error, coordinate};

pub const WIDTH: usize = 4096;
pub const MAX_QUERY: usize = 256;
pub const CHUNK_OVERLAP: usize = 512;
const MAX_CHUNK_BYTES: usize = 32760;

#[derive(Default)]
pub struct TextProjector {
    tail: String,
    ranges: Vec<Value>,
    entries: Vec<Value>,
    tech_entries: Vec<Value>,
    numbers: Vec<Value>,
    si_numbers: Vec<Value>,
    chunks: Vec<Value>,
    chunk_no: i32,
    chunk_prev_tail: String,
    chunk_prev_anchor: String,
    pub count: i64,
    pub incomplete: bool,
    pub first: Option<Value>,
    pub matches: u64,
}

impl TextProjector {
    pub fn end_part(&mut self) {
        self.chunk_no = 0;
        self.reset();
    }

    pub fn reset(&mut self) {
        self.tail.clear();
        self.ranges.clear();
        self.chunk_prev_tail.clear();
        self.chunk_prev_anchor.clear();
    }

    pub fn has_pending(&self) -> bool {
        !self.entries.is_empty()
    }

    pub fn take_entries(&mut self) -> Vec<Value> {
        std::mem::take(&mut self.entries)
    }

    pub fn take_tech_entries(&mut self) -> Vec<Value> {
        std::mem::take(&mut self.tech_entries)
    }

    pub fn take_numbers(&mut self) -> Vec<Value> {
        std::mem::take(&mut self.numbers)
    }

    pub fn take_si_numbers(&mut self) -> Vec<Value> {
        std::mem::take(&mut self.si_numbers)
    }

    pub fn take_chunks(&mut self) -> Vec<Value> {
        std::mem::take(&mut self.chunks)
    }

    pub fn emit(&mut self, text: &str, address: &Value, term: Option<&str>, join: bool) {
        if !join {
            self.reset();
        }
        let mut start = 0;
        while start < text.len() {
            let end = text.floor_char_boundary((start + WIDTH).min(text.len()));
            let prefix = self.tail.len();
            if self.tail.try_reserve(end - start).is_err() {
                self.incomplete = true;
                return;
            }
            self.tail.push_str(&text[start..end]);
            let len = self.tail.len();
            self.ranges
                .push(json!({"address": address, "offset": start, "from": prefix, "to": len}));
            if let Some(q) = term {
                let mut at = (prefix + 1).saturating_sub(q.len());
                at = self.tail.ceil_char_boundary(at);
                while let Some(pos) = self.tail[at..].find(q) {
                    let i = at + pos;
                    self.matches += 1;
                    self.first.get_or_insert_with(
                        || json!({"ranges": self.ranges, "match": [i, i + q.len()]}),
                    );
                    at = self.tail.ceil_char_boundary(i + 1);
                }
            } else if self.tail.contains('\0') {
                self.incomplete = true;
            } else {
                let long = self.tail.split_whitespace().any(|w| w.len() > 2046);
                self.incomplete |= long;
                let frag = self.count;
                let anchor_str = address["ref"].as_str().unwrap_or_default();
                self.entries.push(json!({
                    "anchor": address["ref"],
                    "fragment": frag,
                    "body": self.tail,
                    "mapping": {
                        "prefix": prefix,
                        "ranges": self.ranges,
                        "long": long,
                        "normalized": self.tail.to_lowercase(),
                        "before": self.tail[..prefix].to_lowercase(),
                        "after": self.tail[prefix..].to_lowercase(),
                        "layer": if join { "text" } else { "cell" },
                    }
                }));
                self.tech_entries.push(json!({
                    "anchor": anchor_str,
                    "fragment": frag,
                    "confusable_key": search_tech::confusable_key(&self.tail),
                    "code_tokens": search_tech::extract_code_tokens(&self.tail),
                }));
                let mut ord = 0i32;
                for (num, si) in search_tech::extract_numbers_with_si(&self.tail) {
                    if num.raw_lexeme.chars().count() <= 128 {
                        self.numbers.push(json!({
                            "anchor": anchor_str,
                            "fragment": frag,
                            "ordinal": ord,
                            "raw_lexeme": num.raw_lexeme,
                            "value": num.value,
                            "unit": num.unit,
                            "dimension_group": num.dimension_group,
                        }));
                        self.si_numbers.push(json!({
                            "anchor": anchor_str,
                            "fragment": frag,
                            "ordinal": ord,
                            "si_dimension": si.si_dimension,
                            "si_value": si.si_value,
                            "si_range_low": si.si_range_low,
                            "si_range_high": si.si_range_high,
                            "si_scale_factor": si.si_scale_factor,
                            "dim_tuple_si": si.dim_tuple_si,
                        }));
                        ord += 1;
                    }
                }
                let mut chunk_body = String::new();
                let anchor_from = if !self.chunk_prev_tail.is_empty() {
                    chunk_body.push_str(&self.chunk_prev_tail);
                    chunk_body.push('\n');
                    self.chunk_prev_anchor.clone()
                } else {
                    anchor_str.to_owned()
                };
                let room = MAX_CHUNK_BYTES.saturating_sub(chunk_body.len());
                let take = self.tail.floor_char_boundary(room.min(self.tail.len()));
                chunk_body.push_str(&self.tail[..take]);
                if !chunk_body.is_empty() {
                    self.chunks.push(json!({
                        "chunk_no": self.chunk_no,
                        "anchor_from": anchor_from,
                        "anchor_to": anchor_str,
                        "body": chunk_body,
                    }));
                    self.chunk_no += 1;
                    let tail_start = self
                        .tail
                        .ceil_char_boundary(self.tail.len().saturating_sub(CHUNK_OVERLAP));
                    self.chunk_prev_tail = self.tail[tail_start..].to_owned();
                    self.chunk_prev_anchor = anchor_str.to_owned();
                }
                self.count += 1;
            }
            let drop = self
                .tail
                .floor_char_boundary(len.saturating_sub(term.map_or(MAX_QUERY, str::len) - 1));
            self.tail.drain(..drop);
            self.ranges.retain_mut(|r| {
                let from = r["from"].as_u64().unwrap() as usize;
                let to = r["to"].as_u64().unwrap() as usize;
                if to <= drop {
                    return false;
                }
                r["offset"] =
                    json!(r["offset"].as_u64().unwrap() as usize + drop.saturating_sub(from));
                r["from"] = json!(from.saturating_sub(drop));
                r["to"] = json!(to - drop);
                true
            });
            start = end;
        }
        if !join {
            self.reset();
        }
    }

    pub fn record(&mut self, row: &Value, mut a: Value, term: Option<&str>) -> Result<()> {
        if let Some(text) = row["text"].as_str() {
            a["selector"] = json!({"kind": "record", "path": [row["row"].to_string()]});
            self.emit(text, &a, term, true);
            return Ok(());
        }
        self.reset();
        let Some(cells) = row["cells"].as_object() else {
            self.incomplete = true;
            return Ok(());
        };
        for (key, cell) in cells {
            if !cell["merge_origin"].is_null() && cell["merge_origin"] != *key {
                continue;
            }
            if !cell["master_cell"].is_null() {
                self.incomplete = true;
                continue;
            }
            let value = if cell["type"] == "s" {
                &row["strings"][key]
            } else {
                &cell["cache"]["lexeme"]
            };
            if let Some(text) = value.as_str() {
                ensure!(
                    coordinate(key)?.1 as u64 == row["row"].as_u64().context("row")?,
                    Error::Corrupt
                );
                a["selector"] = json!({"cell": key});
                self.emit(text, &a, term, false);
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn projects_numbers_chunks_and_resets_across_denied_boundary() {
        let mut p = TextProjector::default();
        p.record(
            &json!({"row": 1, "text": "Щит 600×400 сумма 1 200,50 руб."}),
            json!({"ref": "row1"}),
            None,
        )
        .unwrap();
        let nums = p.take_numbers();
        assert!(nums.iter().any(|n| n["value"] == "1200.50"));
        assert!(nums.iter().any(|n| n["value"] == "600"));
        assert_eq!(p.take_chunks().len(), 1);

        // Reset (as on denied anchor) prevents row1 tail from leaking into row2 chunk.
        p.reset();
        p.record(
            &json!({"row": 2, "text": "Вторая часть."}),
            json!({"ref": "row2"}),
            None,
        )
        .unwrap();
        let chunks = p.take_chunks();
        assert_eq!(chunks.len(), 1);
        assert_eq!(chunks[0]["anchor_from"], "row2");
        assert!(!chunks[0]["body"].as_str().unwrap().contains("1 200,50"));
    }
}
