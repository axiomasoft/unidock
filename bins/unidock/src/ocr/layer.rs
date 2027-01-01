//! Operator-only trial. Structure is never rebuilt, selected by head or extended.
use super::*;
use std::time::Instant;
use unidock_core::Permit;
use unidock_pg::ocr::Page;

struct Local;

impl OcrTransport for Local {
    fn request_raw(
        &self,
        request: &Value,
        bytes: &[u8],
        send: &mut GuardedSend<'_>,
    ) -> Result<Vec<u8>> {
        UnixOcrTransport::from_env()?.request_raw(request, bytes, send)
    }
}

fn profile_method(base: String, fingerprint: &str) -> Result<String> {
    if fingerprint.is_empty() {
        return Ok(base);
    }
    ensure!(
        fingerprint.len() == 64
            && fingerprint
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()),
        Error::Configuration
    );
    Ok(hash(format!("ocr-page-v1:{base}:{fingerprint}")))
}

fn current_method() -> Result<String> {
    let fingerprint = match std::env::var("FS_OCR_MODEL_SHA") {
        Ok(value) => value,
        Err(std::env::VarError::NotPresent) => String::new(),
        Err(_) => bail!(Error::Configuration),
    };
    profile_method(hash(METHOD), &fingerprint)
}

fn request(page: &Page, method: &str) -> Result<Value> {
    let v = &page.item["value"];
    let images: Vec<_> = v["image_resources"]
        .as_array()
        .context(Error::Corrupt)?
        .iter()
        .map(|r| &r["object"])
        .collect();
    let mut request = json!({"v":1,"method":method,"sha":page.command.sha,"bytes":page.command.bytes,
        "page":v["page"],"object":v["object"],"rotate":v["rotate"],"chunked":true,"images":images});
    for key in ["operators", "operator_gap", "jbig2_lossy_substitution_risk"] {
        if let Some(value) = v.get(key) {
            request[key] = value.clone();
        }
    }
    // Never forward unbounded annotation payloads to the recognition service.
    if ["image_gap", "annotation_gap", "annotations"]
        .iter()
        .any(|key| v.get(key).is_some())
    {
        request["page_metadata_incomplete"] = json!(true);
    }
    Ok(request)
}

fn observe(
    page: &Page,
    transport: &dyn OcrTransport,
    policy: &Policy,
    bytes: &[u8],
    method: &str,
) -> Result<(OcrPageOutcome, Option<Vec<u8>>)> {
    let budget = read_doc_budget_from_env()?;
    let start = Instant::now();
    let mut req = request(page, method)?;
    req["wire_version"] = json!(2);
    let raw = transport.request_raw(&req, bytes, &mut |send| {
        let permit = policy
            .require(&page.command, "build")
            .map_err(|_| anyhow::anyhow!(Error::Denied))?;
        page.check(&permit)?;
        let result = send(permit.expires);
        permit.check()?;
        result
    });
    let checked = raw.and_then(|buf| {
        ensure!(buf.len() <= wire::MAX_RESPONSE_BYTES, Error::Limit);
        let (_, outcome) = validate::validate_complete(&buf, &req)?;
        Ok((buf, outcome))
    });
    match checked {
        Err(err) if Error::from_anyhow(&err) == Some(Error::Denied) => Err(err),
        Err(_) => Ok((OcrPageOutcome::Unavailable, None)),
        Ok(_) if start.elapsed() > budget => Ok((OcrPageOutcome::Budget, None)),
        Ok((_, OcrPageOutcome::RenderFailed)) => Ok((OcrPageOutcome::RenderFailed, None)),
        Ok((buf, outcome)) => Ok((outcome, Some(buf))),
    }
}

struct Trial<'a> {
    db: &'a mut PgConnection,
    policy: &'a Policy,
    files: &'a Files,
    config: OcrBuildPolicy,
    transport: &'a dyn OcrTransport,
}

impl Trial<'_> {
    async fn run(&mut self, page: &Page, p: Permit, method: &str) -> Result<Permit> {
        let limit = self.config.max_input_bytes.unwrap_or(MAX);
        page.command.validate_bounded(limit)?;
        let Some(attempt) = page.begin(self.db, &p, method).await? else {
            return Ok(p);
        };
        let bytes = self
            .files
            .open_bounded(&attempt.token, &page.command, limit)?;
        drop(p);
        // No policy lock or transaction across the possibly very slow engine reply.
        let (outcome, reply) = observe(page, self.transport, self.policy, &bytes, method)?;
        let p = self.policy.require(&page.command, "put")?;
        page.finish(self.db, &p, attempt, outcome.reason(), reply.as_deref())
            .await?;
        Ok(p)
    }
}

/// Cursor is the first unexamined one-based row of an immutable page.
fn project(
    out: &mut Value,
    page: &Page,
    buf: &[u8],
    needle: Option<&str>,
    start: usize,
) -> Result<()> {
    let method = out["method"].as_str().context(Error::Corrupt)?;
    let (rows, outcome) = validate::decode_with_outcome(buf, &request(page, method)?)?;
    ensure!(out["reason"] == outcome.reason(), Error::Corrupt);
    ensure!((1..=rows.len()).contains(&start), Error::BadSchema);
    let layers = needle.map(|term| search::hit_layers(&rows, term, &page.item["value"]));
    let mut size = 0;
    let mut items = Vec::new();
    out["next"] = Value::Null;
    let mut matched = serde_json::Map::new();
    for (index, row) in rows.into_iter().enumerate().skip(start - 1) {
        if layers.as_ref().is_some_and(|hits| hits[index].is_none()) {
            continue;
        }
        size += json_encoded_len(&row)?;
        if items.len() >= 128 || size > validate::FRAME {
            out["next"] = row["row"].clone();
            break;
        }
        if let Some(layer) = layers.as_ref().and_then(|hits| hits[index]) {
            matched.insert(row["row"].to_string(), json!(layer));
        }
        items.push(row);
    }
    if layers.is_some() {
        out["matched_layers"] = Value::Object(matched);
    }
    out["items"] = Value::Array(items);
    Ok(())
}

pub async fn command(
    db: &mut PgConnection,
    policy: &Policy,
    files: &Files,
    config: OcrBuildPolicy,
    args: &[String],
    emit: impl FnOnce(&Value) -> Result<()>,
) -> Result<()> {
    command_with(db, policy, files, config, args, &Local, emit).await
}

pub async fn command_with(
    db: &mut PgConnection,
    policy: &Policy,
    files: &Files,
    config: OcrBuildPolicy,
    args: &[String],
    transport: &dyn OcrTransport,
    emit: impl FnOnce(&Value) -> Result<()>,
) -> Result<()> {
    ensure!(config.enabled == Some(true), Error::Configuration);
    let [op, snap, n, rest @ ..] = args else {
        bail!(Error::BadSchema)
    };
    let n: usize = n.parse().context(Error::BadSchema)?;
    let current = current_method()?;
    let (action, method, query, start) = match (op.as_str(), rest) {
        ("run", []) => {
            ensure!(n <= max_ocr_pages_with_policy(config)?, Error::Limit);
            ("build", &current, None, None)
        }
        ("list", []) => ("read", &current, None, None),
        ("read", [m, offset @ ..]) if offset.len() <= 1 => ("read", m, None, offset.first()),
        ("search", [m, q, offset @ ..]) if offset.len() <= 1 && (1..=1024).contains(&q.len()) => {
            ("search", m, Some(q.as_str()), offset.first())
        }
        _ => bail!(Error::BadSchema),
    };
    ensure!(
        method.len() == 64
            && method
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()),
        Error::BadSchema
    );
    let start = start
        .map(|s| s.parse::<usize>())
        .transpose()
        .context(Error::BadSchema)?
        .unwrap_or(1);
    let (page, mut p) = Page::open(db, policy, snap, n, action).await?;
    if op == "run" {
        p = Trial {
            db,
            policy,
            files,
            config,
            transport,
        }
        .run(&page, p, method)
        .await?;
    }
    let mut out = if op == "list" {
        json!({"method":current,"versions":page.list(db,&p).await?})
    } else {
        let stored = page.load(db, &p, method).await?;
        let mut out = stored.metadata;
        if op != "run"
            && let Some(buf) = stored.reply
        {
            project(&mut out, &page, &buf, query, start)?;
        }
        out
    };
    out["layer"] = json!("ocr");
    out["quality"] = json!("silver");
    out["address"] = page.item["address"].clone();
    out["page"] = json!(n);
    page.check(&p)?;
    emit(&out)
}

#[cfg(test)]
mod profile_tests {
    use super::*;

    #[test]
    fn deployed_profile_matches_the_socket_handshake() -> Result<()> {
        let base = "a".repeat(64);
        assert_eq!(profile_method(base.clone(), "")?, base);
        assert_eq!(
            profile_method(base.clone(), &"b".repeat(64))?,
            "b75f13ea9c5eaab47a11fea76e46af09cdb4ed5abcc6c070db8e24408934f59a"
        );
        for bad in ["missing", " ", &"z".repeat(64), &"A".repeat(64)] {
            assert!(profile_method(base.clone(), bad).is_err());
        }
        Ok(())
    }
}
