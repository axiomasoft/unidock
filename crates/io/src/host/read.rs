use super::*;
use unidock_core::Permit;

const SCHEMA: &str = include_str!("../../../../schemas/host/v1/host-read.json");
const MAX_RESULT: usize = 25 << 20;

fn host_read_validator() -> &'static jsonschema::Validator {
    static VALIDATOR: std::sync::OnceLock<jsonschema::Validator> = std::sync::OnceLock::new();
    VALIDATOR.get_or_init(|| {
        let schema: Value = serde_json::from_str(SCHEMA).expect("host-read schema json");
        jsonschema::validator_for(&schema).expect("host-read validator")
    })
}

pub fn hello() -> Value {
    json!({"v":1,"id":"hello","op":"hello","payload":{"protocol":"host-read/1",
        "schema":hash(SCHEMA),"max_items":128,"max_result":MAX_RESULT,"chunk":65536}})
}

pub(super) async fn serve_with_admission<F>(
    raw: &[u8],
    id_out: &mut String,
    db: &mut impl HostReader,
    gate: &Policy,
    guard: &mut Option<Permit>,
    content_summary: bool,
    admit: &mut F,
) -> Result<Value>
where
    F: FnMut(unidock_core::hardening::Priority) -> Result<(), Error>,
{
    let req: Envelope<HostRead> =
        serde_json::from_slice(raw).map_err(|_| anyhow::anyhow!(Error::BadSchema))?;
    ensure!(
        req.v == 1 && id(&req.id) && req.op == "host.read",
        Error::BadSchema
    );
    *id_out = req.id;
    admit(unidock_core::hardening::Priority::P1).map_err(errors::admission)?;
    let read = req.payload;
    read.validate()?;
    let c = db.read_binding(&read.receipt).await?;
    let permit = gate.require(&c, "read")?;
    let data = if content_summary {
        db.host_read_with_summary(&permit, &c, &read).await?
    } else {
        db.host_read(&permit, &c, &read).await?
    };
    permit.check()?;
    let mut reply = gate.require(&c, "reply")?;
    ensure!(
        reply.source == permit.source
            && reply.epoch == permit.epoch
            && reply.watermark == permit.watermark
            && reply.denied_anchors == permit.denied_anchors,
        Error::Denied
    );
    reply.expires = reply.expires.min(permit.expires);
    *guard = Some(reply);
    Ok(data)
}

// A legal block plus its addresses can exceed a control frame. Stream the
// JSON data alone, checked by length and digest before the final ACK.
pub(super) fn write(s: &mut UnixStream, mut response: Value, p: &Permit) -> Result<()> {
    let raw = serde_json::to_vec(&response)?;
    p.check()?;
    if raw.len() <= 1 << 20 {
        return send(s, 4, &raw);
    }
    drop(raw);
    let body = serde_json::to_vec(&response["data"])?;
    ensure!(body.len() <= MAX_RESULT, Error::Limit);
    let digest = sha(&body);
    let end = [&(body.len() as u64).to_be_bytes()[..], &digest].concat();
    for chunk in body.chunks(65536) {
        p.check()?;
        send(s, 2, chunk)?;
    }
    p.check()?;
    send(s, 3, &end)?;
    response["data"] = json!({"state":"stream","bytes":body.len(),"sha":hex::encode(digest)});
    p.check()?;
    control(s, 4, &response)
}

pub fn exchange(mut s: UnixStream, raw: &[u8], lose: bool) -> Result<Value> {
    ensure!(credentials(&s)? == (33, 33), Error::Denied);
    let _stop = deadline_guard(&s)?;
    let h = hello();
    control(&mut s, 1, &h)?;
    let ack: Value = serde_json::from_slice(&frame(&mut s, 4)?)?;
    ensure!(
        ack == answer(
            "hello",
            ack["epoch"].as_i64().context("epoch")?,
            h["payload"].clone(),
            None
        ),
        Error::BadSchema
    );
    ensure!((1..=1048576).contains(&raw.len()), Error::Limit);
    send(&mut s, 1, raw)?;
    let mut body = Vec::new();
    let mut ended = false;
    loop {
        let mut head = [0; 5];
        s.read_exact(&mut head)?;
        if lose {
            ensure!(head[0] == 4 || head[0] == 2, Error::BadSchema);
            return Ok(json!({"state":"unknown"}));
        }
        let size = u32::from_be_bytes(head[1..].try_into()?) as usize;
        match head[0] {
            2 if !ended && (1..=65536).contains(&size) && body.len() + size <= MAX_RESULT => {
                let offset = body.len();
                body.resize(offset + size, 0);
                s.read_exact(&mut body[offset..])?;
            }
            3 if !ended && !body.is_empty() && size == 40 => {
                let mut end = [0; 40];
                s.read_exact(&mut end)?;
                ensure!(
                    end[..8] == (body.len() as u64).to_be_bytes() && end[8..] == sha(&body),
                    Error::Corrupt
                );
                ended = true;
            }
            4 if (1..=1048576).contains(&size) => {
                let mut buf = vec![0; size];
                s.read_exact(&mut buf)?;
                let mut reply: Value = serde_json::from_slice(&buf)?;
                let validator = host_read_validator();
                ensure!(validator.is_valid(&reply), Error::BadSchema);
                if !body.is_empty() {
                    ensure!(
                        ended
                            && reply["data"]
                                == json!({"state":"stream","bytes":body.len(),"sha":hash(&body)}),
                        Error::Corrupt
                    );
                    reply["data"] = serde_json::from_slice(&body)?;
                    ensure!(validator.is_valid(&reply), Error::BadSchema);
                }
                ensure!(
                    reply["data"]["state"] != "stream" && reply["status"].is_string(),
                    Error::BadSchema
                );
                if reply["status"] == "ok" {
                    let request: Value = serde_json::from_slice(raw)?;
                    ensure!(
                        request["id"] == reply["id"] && validator.is_valid(&request),
                        Error::BadSchema
                    );
                }
                return Ok(reply);
            }
            _ => anyhow::bail!(Error::BadSchema),
        }
    }
}
