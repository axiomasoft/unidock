//! Minimal PostgreSQL Wire-v3 Unix-socket proxy supporting `DropAfterCommitWal`
//! (drops both sockets right after backend sends `'C'` `COMMIT\0` to trigger SQLSTATE `08006`).
#![allow(dead_code)]
use std::fs;
use std::io::{Read, Write};
use std::net::Shutdown;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::thread;

static PROXY_SEQ: AtomicUsize = AtomicUsize::new(0);

pub struct PgWireProxy {
    dir: PathBuf,
    stop: Arc<AtomicBool>,
    pub drop_after_commit: Arc<AtomicBool>,
    pub drops_triggered: Arc<AtomicUsize>,
    handle: Option<thread::JoinHandle<()>>,
}

impl PgWireProxy {
    pub fn start(upstream_socket_dir: &Path) -> std::io::Result<Self> {
        let seq = PROXY_SEQ.fetch_add(1, Ordering::Relaxed);
        let base = upstream_socket_dir
            .parent()
            .filter(|p| p.to_string_lossy().len() < 75)
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("."));
        let dir = base.join(format!("upx-{}-{seq}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir(&dir)?;
        let listen_path = dir.join(".s.PGSQL.5432");
        let upstream_path = upstream_socket_dir.join(".s.PGSQL.5432");
        let listener = UnixListener::bind(&listen_path)?;
        listener.set_nonblocking(true)?;

        let stop = Arc::new(AtomicBool::new(false));
        let drop_after_commit = Arc::new(AtomicBool::new(false));
        let drops_triggered = Arc::new(AtomicUsize::new(0));
        let stop_c = stop.clone();
        let drop_c = drop_after_commit.clone();
        let hits_c = drops_triggered.clone();

        let handle = thread::spawn(move || {
            while !stop_c.load(Ordering::Relaxed) {
                match listener.accept() {
                    Ok((client, _)) => {
                        let up = match UnixStream::connect(&upstream_path) {
                            Ok(s) => s,
                            Err(_) => continue,
                        };
                        let drop_f = drop_c.clone();
                        let hits_f = hits_c.clone();
                        thread::spawn(move || proxy_conn(client, up, drop_f, hits_f));
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(std::time::Duration::from_millis(5));
                    }
                    Err(_) => break,
                }
            }
        });

        Ok(Self {
            dir,
            stop,
            drop_after_commit,
            drops_triggered,
            handle: Some(handle),
        })
    }

    pub fn socket_dir(&self) -> &Path {
        &self.dir
    }
}

impl Drop for PgWireProxy {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
        let _ = fs::remove_dir_all(&self.dir);
    }
}

fn proxy_conn(
    mut client: UnixStream,
    mut upstream: UnixStream,
    drop_after_commit: Arc<AtomicBool>,
    drops_triggered: Arc<AtomicUsize>,
) {
    let _ = client.set_nonblocking(false);
    let _ = upstream.set_nonblocking(false);
    // Perform optional SSLRequest negotiation before entering tagged Wire-v3 framing.
    let ssl_sent = match forward_startup(&mut client, &mut upstream) {
        Ok(v) => v,
        Err(_) => return,
    };
    if ssl_sent {
        let mut resp = [0u8; 1];
        if upstream.read_exact(&mut resp).is_err() || client.write_all(&resp).is_err() {
            return;
        }
        if resp[0] == b'N' && forward_startup(&mut client, &mut upstream).is_err() {
            return;
        }
    }

    let mut c2u_in = match client.try_clone() {
        Ok(s) => s,
        Err(_) => return,
    };
    let mut c2u_out = match upstream.try_clone() {
        Ok(s) => s,
        Err(_) => return,
    };
    let t = thread::spawn(move || {
        let mut buf = [0u8; 8192];
        while let Ok(n) = c2u_in.read(&mut buf) {
            if n == 0 || c2u_out.write_all(&buf[..n]).is_err() {
                break;
            }
        }
        let _ = c2u_out.shutdown(Shutdown::Write);
    });

    // Backend -> Frontend: inspect message tags for 'C' ("COMMIT\0").
    let mut hdr = [0u8; 5];
    while upstream.read_exact(&mut hdr).is_ok() {
        let tag = hdr[0];
        let len = u32::from_be_bytes([hdr[1], hdr[2], hdr[3], hdr[4]]) as usize;
        if !(4..=(16 << 20)).contains(&len) {
            break;
        }
        let mut body = vec![0u8; len - 4];
        if upstream.read_exact(&mut body).is_err() {
            break;
        }
        let is_commit_complete = tag == b'C' && body.starts_with(b"COMMIT\0");
        if is_commit_complete && drop_after_commit.load(Ordering::Relaxed) {
            drops_triggered.fetch_add(1, Ordering::Relaxed);
            // Drop immediately after PG sent COMMIT completion (simulates SQLSTATE 08006).
            let _ = client.shutdown(Shutdown::Both);
            let _ = upstream.shutdown(Shutdown::Both);
            drop(client);
            drop(upstream);
            break;
        }
        if client.write_all(&hdr).is_err() || client.write_all(&body).is_err() {
            break;
        }
    }
    let _ = t.join();
}

fn forward_startup(client: &mut UnixStream, upstream: &mut UnixStream) -> std::io::Result<bool> {
    let mut len_buf = [0u8; 4];
    client.read_exact(&mut len_buf)?;
    let len = u32::from_be_bytes(len_buf) as usize;
    if !(8..=65536).contains(&len) {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidData,
            "bad startup length",
        ));
    }
    let mut rest = vec![0u8; len - 4];
    client.read_exact(&mut rest)?;
    let code = u32::from_be_bytes([rest[0], rest[1], rest[2], rest[3]]);
    upstream.write_all(&len_buf)?;
    upstream.write_all(&rest)?;
    Ok(code == 80877103) // SSLRequest magic
}
