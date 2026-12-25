pub mod read;
use crate::{Files, Worker, policy_client::Policy};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::{
    io::{self, Read, Write},
    os::{fd::AsRawFd, unix::net::UnixStream},
    time::{Duration, Instant},
};
use unidock_core::{Catalog, HostReader, PolicyGate, ingest};
use unidock_model::*;

pub fn peer(s: &UnixStream, uid: u32) -> Result<()> {
    ensure!(credentials(s)?.0 == uid, Error::Denied);
    Ok(())
}
pub fn credentials(s: &UnixStream) -> Result<(u32, u32)> {
    let mut cred = libc::ucred {
        pid: 0,
        uid: 0,
        gid: 0,
    };
    let mut len = size_of::<libc::ucred>() as u32;
    // Linux supplies immutable credentials of the peer at connect time.
    ensure!(
        unsafe {
            libc::getsockopt(
                s.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_PEERCRED,
                (&mut cred as *mut libc::ucred).cast(),
                &mut len,
            )
        } == 0
            && len as usize == size_of::<libc::ucred>(), // PID can be zero across namespaces.
        Error::Denied
    );
    s.set_read_timeout(Some(Duration::from_secs(5)))?;
    s.set_write_timeout(Some(Duration::from_secs(5)))?;
    Ok((cred.uid, cred.gid))
}
pub fn send(s: &mut UnixStream, kind: u8, body: &[u8]) -> Result<()> {
    ensure!(body.len() <= 1 << 20, Error::Limit);
    s.write_all(&[kind])?;
    s.write_all(&(body.len() as u32).to_be_bytes())?;
    s.write_all(body)?;
    Ok(())
}
pub fn control(s: &mut UnixStream, kind: u8, v: &Value) -> Result<()> {
    send(s, kind, &serde_json::to_vec(v)?)
}
pub fn frame(s: &mut UnixStream, expected: u8) -> Result<Vec<u8>> {
    let mut head = [0; 5];
    s.read_exact(&mut head)?;
    let n = u32::from_be_bytes(head[1..].try_into()?);
    ensure!(
        head[0] == expected && (1..=1048576).contains(&n),
        Error::BadSchema
    );
    let mut body = vec![0; n as usize];
    s.read_exact(&mut body)?;
    Ok(body)
}
pub fn hello() -> Value {
    json!({"v":1,"id":"hello","op":"hello","payload":{"protocol":"host-ingest/1","max_bytes":MAX,"chunk":65536,
 "schema":hash(include_bytes!("../../../schemas/host/v1/host-ingest.json"))}})
}
pub fn answer(id: &str, epoch: i64, data: Value, error: Option<&str>) -> Value {
    json!({"v":1,"id":id,"epoch":epoch,"data":data,"status":if error.is_none(){"ok"}else{"error"},"error":error,"retry":if error==Some("UnknownCommit"){"lookup"}else{"none"}})
}
struct Body<'a> {
    socket: &'a mut UnixStream,
    expected: &'a HostCommand,
    deadline: Instant,
    remaining: usize,
    done: bool,
}
impl<'a> Body<'a> {
    fn new(socket: &'a mut UnixStream, expected: &'a HostCommand, deadline: Instant) -> Self {
        Self {
            socket,
            expected,
            deadline,
            remaining: 0,
            done: false,
        }
    }
}
impl Read for Body<'_> {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        let bad = || io::Error::other(Error::Corrupt);
        if self.done {
            return Ok(0);
        }
        if Instant::now() >= self.deadline {
            return Err(bad());
        }
        if out.is_empty() {
            return Ok(0);
        }
        if self.remaining == 0 {
            let mut head = [0; 5];
            self.socket.read_exact(&mut head)?;
            let n = u32::from_be_bytes(head[1..].try_into().unwrap()) as usize;
            match (head[0], n) {
                (2, 1..=65536) => {
                    self.remaining = n;
                }
                (3, 40) => {
                    let mut end = [0; 40];
                    self.socket.read_exact(&mut end)?;
                    if end[..8] != self.expected.bytes.to_be_bytes()
                        || hex::encode(&end[8..]) != self.expected.sha
                    {
                        return Err(bad());
                    }
                    self.done = true;
                    return Ok(0);
                }
                _ => return Err(bad()),
            }
        }
        let want = out.len().min(self.remaining);
        self.socket.read_exact(&mut out[..want])?;
        self.remaining -= want;
        Ok(want)
    }
}
pub async fn serve(
    s: UnixStream,
    uid: u32,
    db: &mut (impl Catalog + HostReader),
    gate: &Policy,
    store: &Files,
    worker: &Worker,
) -> Result<()> {
    serve_with_admission(s, uid, db, gate, store, worker, |_| Ok(())).await
}

pub async fn serve_with_admission<F>(
    mut s: UnixStream,
    uid: u32,
    db: &mut (impl Catalog + HostReader),
    gate: &Policy,
    store: &Files,
    worker: &Worker,
    mut admit: F,
) -> Result<()>
where
    F: FnMut(unidock_core::hardening::Priority) -> Result<(), Error>,
{
    peer(&s, uid)?;
    let _stop = deadline_guard(&s)?;
    let deadline = Instant::now() + Duration::from_secs(30);
    let incoming = frame(&mut s, 1)?;
    let h = hello();
    let reading = incoming != serde_json::to_vec(&h)?;
    let h = if reading {
        let read = read::hello();
        ensure!(incoming == serde_json::to_vec(&read)?, Error::BadSchema);
        read
    } else {
        h
    };
    let (epoch, _) = gate.barrier()?;
    control(
        &mut s,
        4,
        &answer("hello", epoch, h["payload"].clone(), None),
    )?;
    let mut request_id = "invalid".to_owned();
    let mut reply_guard = None;
    let result: Result<Value> = async {
        // Deserialize directly into closed structs so duplicate keys cannot collapse.
        let raw = frame(&mut s, 1)?;
        if reading {
            return read::serve_with_admission(
                &raw,
                &mut request_id,
                db,
                gate,
                &mut reply_guard,
                &mut admit,
            )
            .await;
        }
        let req: Envelope<HostCommand> =
            serde_json::from_slice(&raw).map_err(|_| anyhow::anyhow!(Error::BadSchema))?;
        ensure!(req.v == 1 && id(&req.id), Error::BadSchema);
        request_id = req.id;
        let c = req.payload;
        c.validate()?;
        let receipt = match req.op.as_str() {
            "host.ingest" => {
                admit(unidock_core::hardening::Priority::P2)?;
                Some(
                    ingest(
                        db,
                        gate,
                        store,
                        worker,
                        &c,
                        &mut Body::new(&mut s, &c, deadline),
                    )
                    .await?,
                )
            }
            "host.status" => {
                admit(unidock_core::hardening::Priority::P1)?;
                db.status(gate.require(&c, "status")?, &c).await?
            }
            _ => anyhow::bail!(Error::BadSchema),
        };
        reply_guard = Some(gate.require(&c, "reply")?);
        if let Some(r) = receipt {
            let mut v = json!(r);
            v["state"] = json!("accepted");
            Ok(v)
        } else {
            Ok(json!({"state":"absent"}))
        }
    }
    .await;
    let response_epoch = gate.barrier()?.0;
    let response = match result {
        Ok(v)
            if response_epoch == epoch
                && reply_guard
                    .as_ref()
                    .is_some_and(|p| p.epoch == epoch && p.check().is_ok()) =>
        {
            answer(&request_id, epoch, v, None)
        }
        Ok(_) => answer(&request_id, response_epoch, Value::Null, Some("Denied")),
        Err(e) => {
            let code = if e
                .downcast_ref::<std::io::Error>()
                .is_some_and(|err| err.raw_os_error() == Some(libc::ENOSPC))
            {
                "Limit"
            } else {
                match Error::from_anyhow(&e) {
                    Some(
                        err @ (Error::BadSchema
                        | Error::Denied
                        | Error::Limit
                        | Error::Conflict
                        | Error::Corrupt
                        | Error::Encrypted
                        | Error::Ambiguous
                        | Error::Unsupported
                        | Error::RequiresExpansion
                        | Error::UnknownCommit),
                    ) => err.code(),
                    _ => "Unavailable",
                }
            };
            answer(&request_id, epoch, Value::Null, Some(code))
        }
    };
    if let Some(reason) = response["error"].as_str() {
        eprintln!("ingress refused reason={reason}");
    }
    if reading && response["status"] == "ok" {
        return read::write(
            &mut s,
            response,
            reply_guard.as_ref().context(Error::Denied)?,
        );
    }
    control(&mut s, 4, &response).context("response")
}

// SO_RCVTIMEO alone permits an unbounded trickle within a frame.
fn deadline_guard(s: &UnixStream) -> Result<std::sync::mpsc::Sender<()>> {
    let (tx, rx) = std::sync::mpsc::channel();
    let socket = s.try_clone()?;
    std::thread::spawn(move || {
        if let Err(std::sync::mpsc::RecvTimeoutError::Timeout) =
            rx.recv_timeout(Duration::from_secs(30))
        {
            let _ = socket.shutdown(std::net::Shutdown::Both);
        }
    });
    Ok(tx)
}
pub fn packet(c: &HostCommand, status: bool) -> Vec<u8> {
    serde_json::to_vec(
        &json!({"v":1,"op":if status{"host.status"}else{"host.ingest"},"id":"send","payload":c}),
    )
    .unwrap()
}
pub fn handshake(s: &mut UnixStream) -> Result<()> {
    let h = hello();
    control(s, 1, &h)?;
    let response: Value = serde_json::from_slice(&frame(s, 4)?)?;
    ensure!(
        response
            == answer(
                "hello",
                response["epoch"].as_i64().context("epoch")?,
                h["payload"].clone(),
                None
            ),
        "hello"
    );
    Ok(())
}
pub fn exchange(
    mut s: UnixStream,
    source: &str,
    c: &HostCommand,
    bytes: Option<&[u8]>,
    lose_reply: bool,
) -> Result<Value> {
    ensure!(credentials(&s)? == (33, 33), Error::Denied);
    let _stop = deadline_guard(&s)?;
    handshake(&mut s)?;
    send(&mut s, 1, &packet(c, bytes.is_none()))?;
    if let Some(data) = bytes {
        for chunk in data.chunks(65536) {
            if send(&mut s, 2, chunk).is_err() {
                break;
            }
        }
        let _ = send(
            &mut s,
            3,
            &[&(data.len() as u64).to_be_bytes()[..], &sha(data)].concat(),
        );
    }
    if lose_reply {
        // The server emits the result header only after finishing the request.
        let mut kind = [0];
        s.read_exact(&mut kind)?;
        ensure!(kind == [4], Error::BadSchema);
        return Ok(json!({"state":"unknown","retry":"lookup"}));
    }
    let reply: Value = serde_json::from_slice(&frame(&mut s, 4)?)?;
    ensure!(reply["id"] == "send" && reply["v"] == 1, Error::BadSchema);
    if reply["data"]["state"] == "accepted" {
        ensure!(
            reply["data"]["request_sha"] == hex::encode(c.fingerprint_for(source))
                && reply["data"]["replica_alive"] == true,
            Error::Conflict
        );
    }
    Ok(reply)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn send_rejects_oversized_frame() {
        let (mut tx, _rx) = UnixStream::pair().unwrap();
        let big = vec![0u8; (1 << 20) + 1];
        assert_eq!(
            Error::from_anyhow(&send(&mut tx, 2, &big).unwrap_err()),
            Some(Error::Limit)
        );
    }

    #[test]
    fn body_supports_small_buffer_partial_reads() {
        let (mut tx, mut rx) = UnixStream::pair().unwrap();
        let payload = vec![b'x'; 65536];
        let cmd: HostCommand = serde_json::from_value(json!({
            "v": 1,
            "delivery_key": "k1",
            "external": {"kind": "document", "object_key": "o1", "version_key": "v1", "occurrence": "direct"},
            "version_no": 1,
            "origin": [],
            "acl": "acl",
            "bytes": payload.len() as u64,
            "sha": hash(&payload),
        }))
        .unwrap();
        let p_copy = payload.clone();
        let writer = std::thread::spawn(move || {
            send(&mut tx, 2, &p_copy).unwrap();
            let mut end = (p_copy.len() as u64).to_be_bytes().to_vec();
            end.extend_from_slice(&sha(&p_copy));
            send(&mut tx, 3, &end).unwrap();
        });
        let mut body = Body::new(&mut rx, &cmd, Instant::now() + Duration::from_secs(5));
        let mut out = Vec::new();
        let mut small = [0u8; 1024];
        loop {
            let n = body.read(&mut small).unwrap();
            if n == 0 {
                break;
            }
            out.extend_from_slice(&small[..n]);
        }
        writer.join().unwrap();
        assert_eq!(out, payload);
    }
}
