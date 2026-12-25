//! Optional local derivative. The structural reader never owns a socket or sees the database.
use super::*;
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant};

pub(super) const METHOD: &[u8] = include_bytes!("../../../adapters/ocr/method.lock");
const FRAME: usize = 1 << 20;
const BUDGET: usize = 16 << 20;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum OcrProfile {
    Ocr,
    Prepared,
    CellBlock,
    CellLine,
}

impl OcrProfile {
    fn parse(raw: &str) -> Option<Self> {
        match raw {
            "ocr" => Some(Self::Ocr),
            "prepared" => Some(Self::Prepared),
            "cell_block" => Some(Self::CellBlock),
            "cell_line" => Some(Self::CellLine),
            _ => None,
        }
    }
}

fn validate_channel_path(raw: &str) -> Result<PathBuf> {
    ensure!(!raw.is_empty() && raw.len() <= 256, Error::Configuration);
    let path = Path::new(raw);
    ensure!(
        path.is_absolute() && !path.components().any(|c| matches!(c, Component::ParentDir)),
        Error::Configuration
    );
    Ok(path.to_path_buf())
}

fn channel_path() -> Result<PathBuf> {
    let raw = std::env::var("FS_OCR_SOCKET").map_err(|_| anyhow::anyhow!(Error::Configuration))?;
    validate_channel_path(&raw)
}

pub fn layers(catalog: &Value, pages: &[Value]) -> Vec<Value> {
    if catalog["format"] != "pdf" {
        return vec![];
    }
    let method = hash(METHOD);
    (1..=pages.len().min(32))
        .map(|n| {
            json!({
                "part":format!("ocr{n}"),"name":"ocr/1","format":"pdf",
                "page":n,"base":pages[n-1]["part"],"method":method,
                "ordinal":pages.len()+n-1,"path":format!("/pages/{n}/ocr/1")
            })
        })
        .collect()
}

fn decode(buf: &[u8], request: &Value) -> Result<Vec<Value>> {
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
            i < 4096 && serde_json::to_vec(data)?.len() <= 65536,
            Error::Limit
        );
        ensure!(
            if i == 0 {
                kind == "region"
            } else {
                matches!(
                    kind,
                    "word" | "line" | "table" | "cell" | "native" | "placement"
                )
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
        }
        if kind == "word" || kind == "cell" {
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
    Ok(rows)
}

fn receive(mut socket: UnixStream, request: &Value) -> Result<Vec<Value>> {
    let mut len = [0u8; 4];
    socket.read_exact(&mut len)?;
    let len = u32::from_be_bytes(len) as usize;
    ensure!((1..=FRAME).contains(&len), Error::Limit);
    let mut buf = vec![0; len];
    socket.read_exact(&mut buf)?;
    decode(&buf, request)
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
    ) -> Result<Vec<Value>> {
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
        packets(receive(socket, request)?)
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
                    "SELECT count(*),coalesce(sum(raw_size),0)::bigint FROM block WHERE snap=$1 AND part=$2")
                    .bind(snap).bind(part).fetch_one(&mut *self.db).await?;
                ensure!(count == saved.len() as i64, Error::Corrupt);
                remaining = remaining
                    .checked_sub(usize::try_from(size)?)
                    .context(Error::Corrupt)?;
                continue;
            }
            let request = json!({"v":1,"method":loc["method"],"sha":c.sha,"bytes":bytes.len(),
                "page":loc["page"],"object":page["object"],"rotate":page["rotate"],
                "images":page["image_resources"].as_array().context("resources")?.iter().map(|r|&r["object"]).collect::<Vec<_>>()});
            let (mut data, mut reason) =
                if start.elapsed() > Duration::from_secs(480) || remaining == 0 {
                    (vec![], "ocr_budget")
                } else {
                    match self.request_page(c, epoch, &request, bytes) {
                        Ok(data) => (data, "ocr_unverified"),
                        Err(e) if Error::from_anyhow(&e) == Some(Error::Denied) => return Err(e),
                        Err(_) => (vec![], "ocr_unavailable"),
                    }
                };
            let size: usize = data.iter().map(|v| v.to_string().len()).sum();
            if size > remaining {
                reason = "ocr_budget";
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
                let permit = self.policy.require(c, "put")?;
                ensure!(
                    permit.epoch == epoch && permit.denied_anchors.is_empty(),
                    Error::Denied
                );
                if let Some((old, map)) = saved.get(n) {
                    ensure!(*old == sha && *map == addresses, Error::CursorConflict);
                } else {
                    put(self.db, &lease, n as i32, row, &span, Cut::None).await?;
                }
                proofs.push(hash(
                    json!([
                        n,
                        "json1",
                        hash(json!([snap, part, loc]).to_string()),
                        raw.len(),
                        sha,
                        sha,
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

        assert!(validate_channel_path("/run/fasynthes/ocr.sock").is_ok());
        assert!(validate_channel_path("").is_err());
        assert!(validate_channel_path("relative/ocr.sock").is_err());
        assert!(validate_channel_path("/run/../ocr.sock").is_err());
    }
}
