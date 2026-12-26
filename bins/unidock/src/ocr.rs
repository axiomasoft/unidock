//! Optional local derivative. The structural reader never owns a socket or sees the database.
use super::*;
use anyhow::bail;
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::time::{Duration, Instant};

pub use unidock_core::ocr_plan::{
    DEFAULT_MAX_OCR_PAGES, OcrPageOutcome, OcrProfile, is_valid_observation_kind,
    parse_max_ocr_pages, plan_ocr_layers, validate_channel_path,
};

pub(super) const METHOD: &[u8] = include_bytes!("../../../engines/ocr/method.lock");
const FRAME: usize = 1 << 20;
const MAX_RESPONSE_BYTES: usize = 32 << 20;
const MAX_OCR_ROWS: usize = 65_536;
const BUDGET: usize = 256 << 20;

pub fn max_ocr_pages() -> Result<usize> {
    match std::env::var("FS_OCR_MAX_PAGES") {
        Ok(val) => parse_max_ocr_pages(Some(&val)),
        Err(std::env::VarError::NotPresent) => Ok(DEFAULT_MAX_OCR_PAGES),
        Err(_) => bail!(Error::Configuration),
    }
}

fn channel_path() -> Result<PathBuf> {
    let raw = std::env::var("FS_OCR_SOCKET").map_err(|_| anyhow::anyhow!(Error::Configuration))?;
    validate_channel_path(&raw)
}

#[cfg(test)]
fn layers(catalog: &Value, pages: &[Value]) -> Vec<Value> {
    layers_with_limit(catalog, pages, DEFAULT_MAX_OCR_PAGES)
}

pub fn layers_with_limit(catalog: &Value, pages: &[Value], max_pages: usize) -> Vec<Value> {
    plan_ocr_layers(catalog, pages, max_pages, &hash(METHOD))
}

fn decode_with_outcome(buf: &[u8], request: &Value) -> Result<(Vec<Value>, OcrPageOutcome)> {
    let mut reply: Value = serde_json::from_slice(buf)?;
    ensure!(
        serde_json::to_vec(&reply)? == buf && reply["request"] == *request,
        Error::Corrupt
    );
    let values = reply["records"].take();
    let region = &values[0];
    ensure!(
        region["object"] == request["object"]
            && region["object"].is_array()
            && region["rotate"] == request["rotate"]
            && region["profiles"].is_object()
            && region["gaps"].is_array(),
        "identity"
    );
    let outcome = OcrPageOutcome::from_status(region["status"].as_str())?;
    if region.get("status").is_some() && !region["status"].is_string() {
        bail!(Error::BadSchema);
    }
    let references = |words: &Value, profile: &str, before: usize| -> Result<()> {
        let ids = words.as_array().context("words")?;
        ensure!(!ids.is_empty(), "words");
        for id in ids {
            let n = id.as_u64().context("word")? as usize;
            ensure!(
                n > 0
                    && n <= before
                    && values[n - 1]["kind"] == "word"
                    && values[n - 1]["profile"] == profile,
                "reference"
            );
        }
        Ok(())
    };
    let mut rows = vec![];
    for (i, data) in values.as_array().context("records")?.iter().enumerate() {
        let kind = data["kind"].as_str().context("kind")?;
        ensure!(
            i < MAX_OCR_ROWS && serde_json::to_vec(data)?.len() <= 262_144,
            Error::Limit
        );
        ensure!(
            if i == 0 {
                kind == "region"
            } else {
                is_valid_observation_kind(kind)
            },
            "kind"
        );
        if kind == "word" || kind == "line" {
            let profile = data["profile"].as_str().context("profile")?;
            ensure!(
                OcrProfile::parse(profile).is_some() && region["profiles"][profile].is_object(),
                "profile"
            );
            if kind == "line" {
                references(&data["words"], profile, i)?;
            } else {
                ensure!(data["text"].is_string(), "text");
            }
        }
        if kind == "cell" {
            for (profile, reading) in data["readings"].as_object().context("readings")? {
                references(&reading["words"], profile, i)?;
            }
            if let Some(sec) = data.get("secondary_readings") {
                let sec_obj = sec.as_object().context("secondary_readings")?;
                for (_name, reading) in sec_obj {
                    ensure!(
                        reading.is_object() && reading["text"].is_string(),
                        "secondary_readings"
                    );
                }
            }
            if let Some(res) = data.get("resolution") {
                let res_obj = res.as_object().context("resolution")?;
                if let Some(winner) = res_obj.get("winner") {
                    ensure!(winner.is_null() || winner.is_string(), "resolution");
                }
                if let Some(method) = res_obj.get("method") {
                    ensure!(method.is_string(), "resolution");
                }
            }
        }
        if kind == "seal" {
            for field in ["chromatic_ratio", "confidence"] {
                let val = data[field].as_f64().context(field)?;
                ensure!(val.is_finite() && (0.0..=1.0).contains(&val), field);
            }
        }
        if kind == "word" || kind == "cell" || kind == "seal" {
            let points = data["pdf_mpt"].as_array().context("coordinates")?;
            ensure!(
                points.len() == 4
                    && points
                        .iter()
                        .all(|p| p.as_array().is_some_and(|v| v.len() == 2
                            && v.iter().all(|n| n
                                .as_i64()
                                .is_some_and(|x| x.unsigned_abs() <= 1_000_000_000)))),
                "coordinates"
            );
        }
        // Never allow an engine to supply database keys, selectors, fragments or cells.
        rows.push(
            json!({"row":i+1,"cells":{},"strings":{},"v":1,"page":request["page"],
            "source_sha":request["sha"],"method":request["method"],"observation":data}),
        );
    }
    ensure!(!rows.is_empty(), "empty");
    Ok((rows, outcome))
}

#[cfg(test)]
fn decode(buf: &[u8], request: &Value) -> Result<Vec<Value>> {
    decode_with_outcome(buf, request).map(|(rows, _)| rows)
}

fn receive(mut socket: UnixStream, request: &Value) -> Result<(Vec<Value>, OcrPageOutcome)> {
    let buf = if request["chunked"] == true {
        let mut all = Vec::new();
        loop {
            let mut len = [0u8; 4];
            socket.read_exact(&mut len)?;
            let chunk_len = u32::from_be_bytes(len) as usize;
            if chunk_len == 0 {
                break;
            }
            ensure!(chunk_len <= FRAME, Error::Limit);
            ensure!(all.len() + chunk_len <= MAX_RESPONSE_BYTES, Error::Limit);
            let mut chunk = vec![0; chunk_len];
            socket.read_exact(&mut chunk)?;
            all.extend_from_slice(&chunk);
        }
        ensure!(!all.is_empty(), Error::Limit);
        all
    } else {
        let mut len = [0u8; 4];
        socket.read_exact(&mut len)?;
        let len = u32::from_be_bytes(len) as usize;
        ensure!((1..=MAX_RESPONSE_BYTES).contains(&len), Error::Limit);
        let mut buf = vec![0; len];
        socket.read_exact(&mut buf)?;
        buf
    };
    decode_with_outcome(&buf, request)
}

fn packets(rows: Vec<Value>) -> Result<Vec<Value>> {
    let mut result = vec![];
    for chunk in rows.chunks(128) {
        let value = json!({"v":1,"kind":"rows","cells":{},"strings":{},"records":chunk});
        ensure!(serde_json::to_vec(&value)?.len() <= FRAME, Error::Limit);
        result.push(value);
    }
    Ok(result)
}

impl Runtime<'_> {
    fn request_page(
        &self,
        c: &HostCommand,
        epoch: i64,
        request: &Value,
        bytes: &[u8],
    ) -> Result<(Vec<Value>, OcrPageOutcome)> {
        let mut socket = UnixStream::connect(channel_path()?)?;
        socket.set_write_timeout(Some(Duration::from_secs(3)))?;
        let header = serde_json::to_vec(request)?;
        ensure!(header.len() <= 32768, Error::Limit);
        socket.set_read_timeout(Some(Duration::from_secs(3)))?;
        let mut method = [0; 32];
        socket.read_exact(&mut method)?;
        ensure!(hex::encode(method) == request["method"], "method");
        {
            let permit = self
                .policy
                .require(c, "build")
                .map_err(|_| anyhow::anyhow!(Error::Denied))?;
            ensure!(
                permit.epoch == epoch && permit.denied_anchors.is_empty(),
                Error::Denied
            );
            permit.check()?;
            socket.write_all(&(header.len() as u32).to_be_bytes())?;
            socket.write_all(&header)?;
            socket.write_all(bytes)?;
        }
        socket.set_read_timeout(Some(Duration::from_secs(42)))?;
        let (rows, outcome) = receive(socket, request)?;
        Ok((packets(rows)?, outcome))
    }

    pub(super) async fn derive(
        &mut self,
        c: &HostCommand,
        snap: &str,
        epoch: i64,
        bytes: &[u8],
        layers: &[Value],
        pages: &[Value],
    ) -> Result<()> {
        let mut remaining = BUDGET;
        let start = Instant::now();
        for (loc, page) in layers.iter().zip(pages) {
            let part = loc["part"].as_str().context("part")?;
            let lease = claim(self.db, epoch, &format!("{snap}-{part}")).await?;
            let saved = prefix(self.db, &lease).await?;
            if lease.done {
                // A sealed part survives loss of its engine. Verify stored blocks, account their
                // actual size and never hand its source to the engine a second time.
                let (count, size): (i64,i64) = sqlx::query_as(
                    "SELECT count(*),coalesce(sum(raw_size),0)::bigint FROM lib_block WHERE snap=$1 AND part=$2")
                    .bind(snap).bind(part).fetch_one(&mut *self.db).await?;
                ensure!(count == saved.len() as i64, Error::Corrupt);
                remaining = remaining
                    .checked_sub(usize::try_from(size)?)
                    .context(Error::Corrupt)?;
                continue;
            }
            let mut request = json!({"v":1,"method":loc["method"],"sha":c.sha,"bytes":bytes.len(),
                "page":loc["page"],"object":page["object"],"rotate":page["rotate"],"chunked":true,
                "images":page["image_resources"].as_array().context("resources")?.iter().map(|r|&r["object"]).collect::<Vec<_>>()});
            if let Some(ops) = page.get("operators") {
                request["operators"] = ops.clone();
            }
            let (mut data, mut reason) =
                if start.elapsed() > Duration::from_secs(480) || remaining == 0 {
                    (vec![], OcrPageOutcome::Budget.reason())
                } else {
                    match self.request_page(c, epoch, &request, bytes) {
                        Ok((data, outcome)) => (data, outcome.reason()),
                        Err(e) if Error::from_anyhow(&e) == Some(Error::Denied) => return Err(e),
                        Err(_) => (vec![], OcrPageOutcome::Unavailable.reason()),
                    }
                };
            let size: usize = data.iter().map(|v| v.to_string().len()).sum();
            if size > remaining {
                reason = OcrPageOutcome::Budget.reason();
                data.clear();
            } else {
                remaining -= size;
            }
            let mut proofs = vec![];
            ensure!(saved.len() <= data.len(), Error::CursorConflict);
            for (n, row) in data.iter().enumerate() {
                let span = bounds(row);
                let addresses = refs(part, row, &span)?;
                let raw = serde_json::to_vec(row)?;
                let sha = hash(&raw);
                let codec = BlockCodec::Json1.select_for_write(raw.len());
                let packed_sha = hash(encode_block(codec, &raw)?);
                let permit = self.policy.require(c, "put")?;
                ensure!(
                    permit.epoch == epoch && permit.denied_anchors.is_empty(),
                    Error::Denied
                );
                if let Some((old, map)) = saved.get(n) {
                    ensure!(*old == sha && *map == addresses, Error::CursorConflict);
                } else {
                    put_with_codec(self.db, &lease, n as i32, row, &span, codec, Cut::None).await?;
                }
                proofs.push(hash(
                    json!([
                        n,
                        codec.as_str(),
                        hash(json!([snap, part, loc]).to_string()),
                        raw.len(),
                        sha,
                        packed_sha,
                        span,
                        hash(addresses.to_string())
                    ])
                    .to_string(),
                ));
            }
            finish(self.db, &lease, &proofs, loc, Some(reason)).await?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bind_and_confine() -> Result<()> {
        let req = json!({"page":1,"object":[1,0],"rotate":0,"sha":"source","method":"version"});
        let mut reply = json!({"request":req,"records":[{"kind":"region","object":[1,0],"rotate":0,"profiles":{"ocr":{}},"gaps":[],"row":9,"segment":0}]});
        let rows = decode(&serde_json::to_vec(&reply)?, &req)?;
        ensure!(rows[0]["row"] == 1 && rows[0]["segment"].is_null());
        ensure!(decode(&serde_json::to_vec(&reply)?, &json!({"page":2})).is_err());
        reply["records"]
            .as_array_mut()
            .unwrap()
            .push(json!({"kind":"line","profile":"ocr","words":[1]}));
        ensure!(decode(&serde_json::to_vec(&reply)?, &req).is_err());
        ensure!(layers(&json!({"format":"xlsx"}), &[json!({})]).is_empty());
        Ok(())
    }

    #[test]
    fn reject_invalid_records_and_cap_layers() -> Result<()> {
        let req = json!({"page":1,"object":[1,0],"rotate":0,"sha":"source","method":"version"});
        // Empty records rejected
        let empty = json!({"request":req,"records":[]});
        ensure!(decode(&serde_json::to_vec(&empty)?, &req).is_err());
        // Unknown profile rejected
        let bad_profile = json!({"request":req,"records":[
            {"kind":"region","object":[1,0],"rotate":0,"profiles":{"ocr":{}},"gaps":[]},
            {"kind":"word","profile":"unknown","text":"1","pdf_mpt":[[0,0],[1,0],[1,1],[0,1]]}
        ]});
        ensure!(decode(&serde_json::to_vec(&bad_profile)?, &req).is_err());
        // Out-of-range coordinate rejected
        let bad_coord = json!({"request":req,"records":[
            {"kind":"region","object":[1,0],"rotate":0,"profiles":{"ocr":{}},"gaps":[]},
            {"kind":"word","profile":"ocr","text":"1","pdf_mpt":[[2_000_000_000,0],[1,0],[1,1],[0,1]]}
        ]});
        ensure!(decode(&serde_json::to_vec(&bad_coord)?, &req).is_err());
        // 40-page PDF caps at 32 deterministic ocr parts sharing method SHA
        let pages: Vec<Value> = (1..=40)
            .map(|n| json!({"part":format!("part{n}")}))
            .collect();
        let out = layers(&json!({"format":"pdf"}), &pages);
        ensure!(out.len() == 32);
        ensure!(out[0]["part"] == "ocr1" && out[31]["part"] == "ocr32");
        let expected_method = hash(METHOD);
        ensure!(out.iter().all(|v| v["method"] == expected_method));
        Ok(())
    }

    #[test]
    fn ocr_profile_and_channel_validation() {
        assert_eq!(OcrProfile::parse("ocr"), Some(OcrProfile::Ocr));
        assert_eq!(OcrProfile::parse("prepared"), Some(OcrProfile::Prepared));
        assert_eq!(OcrProfile::parse("cell_block"), Some(OcrProfile::CellBlock));
        assert_eq!(OcrProfile::parse("cell_line"), Some(OcrProfile::CellLine));
        assert_eq!(OcrProfile::parse("local6"), None);
        assert_eq!(OcrProfile::parse("local7"), None);
        assert_eq!(OcrProfile::parse("unknown"), None);

        assert!(validate_channel_path("/run/unidock/ocr.sock").is_ok());
        assert!(validate_channel_path("").is_err());
        assert!(validate_channel_path("relative/ocr.sock").is_err());
        assert!(validate_channel_path("/run/../ocr.sock").is_err());
    }

    #[test]
    fn max_pages_limit_and_three_ocr_outcomes() -> Result<()> {
        assert_eq!(parse_max_ocr_pages(None)?, DEFAULT_MAX_OCR_PAGES);
        assert_eq!(parse_max_ocr_pages(Some("64"))?, 64);
        assert_eq!(parse_max_ocr_pages(Some("1024"))?, 1024);
        assert_eq!(parse_max_ocr_pages(Some("2048"))?, 2048);
        for bad in ["0", "100001", "abc", "-1"] {
            assert_eq!(
                Error::from_anyhow(&parse_max_ocr_pages(Some(bad)).unwrap_err()),
                Some(Error::Configuration)
            );
        }

        let pages: Vec<Value> = (1..=100)
            .map(|n| json!({"part":format!("part{n}")}))
            .collect();
        assert_eq!(
            layers_with_limit(&json!({"format":"pdf"}), &pages, 64).len(),
            64
        );
        assert_eq!(
            layers_with_limit(&json!({"format":"pdf"}), &pages, 5000).len(),
            100
        );

        let req = json!({"page":1,"object":[1,0],"rotate":0,"sha":"source","method":"version"});
        for (status, expected, reason) in [
            (None, OcrPageOutcome::Ok, "ocr_unverified"),
            (Some("OK"), OcrPageOutcome::Ok, "ocr_unverified"),
            (Some("NATIVE_ONLY"), OcrPageOutcome::Ok, "ocr_unverified"),
            (
                Some("EMPTY_RENDER"),
                OcrPageOutcome::EmptyRender,
                "empty_render",
            ),
            (
                Some("RENDER_FAILED"),
                OcrPageOutcome::RenderFailed,
                "render_failed",
            ),
            (Some("OCR_EMPTY"), OcrPageOutcome::OcrEmpty, "ocr_empty"),
        ] {
            let mut region =
                json!({"kind":"region","object":[1,0],"rotate":0,"profiles":{},"gaps":[]});
            if let Some(s) = status {
                region["status"] = json!(s);
            }
            let reply = json!({"request":req,"records":[region]});
            let (_, outcome) = decode_with_outcome(&serde_json::to_vec(&reply)?, &req)?;
            assert_eq!(outcome, expected);
            assert_eq!(outcome.reason(), reason);
        }
        let bad = json!({"request":req,"records":[{"kind":"region","status":"UNKNOWN","object":[1,0],"rotate":0,"profiles":{},"gaps":[]}]});
        assert_eq!(
            Error::from_anyhow(&decode_with_outcome(&serde_json::to_vec(&bad)?, &req).unwrap_err()),
            Some(Error::BadSchema)
        );
        let non_str = json!({"request":req,"records":[{"kind":"region","status":123,"object":[1,0],"rotate":0,"profiles":{},"gaps":[]}]});
        assert_eq!(
            Error::from_anyhow(
                &decode_with_outcome(&serde_json::to_vec(&non_str)?, &req).unwrap_err()
            ),
            Some(Error::BadSchema)
        );
        Ok(())
    }

    #[test]
    fn accepts_v2_seal_multi_table_secondary_and_resolution() -> Result<()> {
        let req = json!({"page":1,"object":[1,0],"rotate":0,"sha":"source","method":"version"});
        let pt = json!([[0, 0], [1000, 0], [1000, 500], [0, 500]]);
        let reply = json!({
            "request": req,
            "records": [
                {"kind":"region","object":[1,0],"rotate":0,"profiles":{"ocr":{},"prepared":{}},"gaps":[]},
                {"kind":"word","profile":"ocr","text":"10","pdf_mpt":pt},
                {"kind":"seal","pdf_mpt":pt,"chromatic_ratio":0.25,"confidence":0.91},
                {"kind":"table","table_id":0,"x":[0,10],"y":[0,10]},
                {
                    "kind":"cell","table_id":0,"rows":[0,1],"columns":[0,1],"pdf_mpt":pt,
                    "readings":{"ocr":{"words":[2],"text":"10"}},
                    "secondary_readings":{"eslav":{"text":"10","confidence":0.98},"cell_symbol":{"text":"10"}},
                    "resolution":{"winner":"eslav","method":"verified_repair","resolved_conflict":true}
                },
                {"kind":"table","table_id":1,"x":[0,10],"y":[20,30]},
                {"kind":"cell","table_id":1,"rows":[0,1],"columns":[0,1],"pdf_mpt":pt,"readings":{"ocr":{"words":[2],"text":"10"}}}
            ]
        });
        let (rows, outcome) = decode_with_outcome(&serde_json::to_vec(&reply)?, &req)?;
        assert_eq!(outcome, OcrPageOutcome::Ok);
        assert_eq!(rows.len(), 7);
        assert_eq!(rows[0]["v"], 1);
        assert_eq!(rows[2]["observation"]["kind"], "seal");
        assert_eq!(
            rows[4]["observation"]["secondary_readings"]["eslav"]["text"],
            "10"
        );
        assert_eq!(rows[4]["observation"]["resolution"]["winner"], "eslav");

        // Reject invalid seal chromatic_ratio > 1.0
        let bad_seal = json!({
            "request": req,
            "records": [
                {"kind":"region","object":[1,0],"rotate":0,"profiles":{},"gaps":[]},
                {"kind":"seal","pdf_mpt":pt,"chromatic_ratio":1.5,"confidence":0.9}
            ]
        });
        assert!(decode_with_outcome(&serde_json::to_vec(&bad_seal)?, &req).is_err());

        // Reject secondary_readings lacking string text
        let bad_sec = json!({
            "request": req,
            "records": [
                {"kind":"region","object":[1,0],"rotate":0,"profiles":{"ocr":{}},"gaps":[]},
                {"kind":"word","profile":"ocr","text":"10","pdf_mpt":pt},
                {"kind":"cell","pdf_mpt":pt,"readings":{"ocr":{"words":[2],"text":"10"}},"secondary_readings":{"eslav":{"text":42}}}
            ]
        });
        assert!(decode_with_outcome(&serde_json::to_vec(&bad_sec)?, &req).is_err());
        Ok(())
    }
}
