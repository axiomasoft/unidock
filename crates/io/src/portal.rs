//! Explicit standalone SSRF-hardened HTTP adapter (D00, NT-01..NT-02).
//! All IP/host/ETag rules live in `unidock_core::net_policy`.
use anyhow::{Context, Result, ensure};
use reqwest::{
    Url,
    blocking::Client,
    header::{ACCEPT_ENCODING, ETAG, IF_MATCH},
};
use std::io::Read;
use std::net::{IpAddr, SocketAddr, ToSocketAddrs};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use std::time::Duration;
pub use unidock_core::net_policy::{DirectPolicy, is_forbidden_ip};
use unidock_core::net_policy::{
    normalize_host, validate_endpoint_parts, validate_etag, validate_resolved_addrs,
};
use unidock_model::Error;
use unidock_model::{HostCommand, MAX, hash};

fn resolve_and_validate(
    endpoint: &Url,
    policy: &DirectPolicy,
) -> Result<(String, Vec<SocketAddr>)> {
    let host = validate_endpoint_parts(
        endpoint.scheme(),
        endpoint.host_str(),
        !endpoint.username().is_empty() || endpoint.password().is_some(),
        endpoint.fragment().is_some(),
        policy,
    )?;
    let raw_host = endpoint.host_str().context(Error::Denied)?;
    ensure!(!raw_host.ends_with('.'), Error::Denied);
    let port = endpoint.port_or_known_default().context(Error::Denied)?;
    let resolved: Vec<SocketAddr> = if let Ok(ip) = host.parse::<IpAddr>() {
        vec![SocketAddr::new(ip, port)]
    } else {
        (raw_host, port)
            .to_socket_addrs()
            .map_err(|_| anyhow::anyhow!(Error::Unavailable))?
            .collect()
    };
    validate_resolved_addrs(&resolved, policy)?;
    Ok((host, resolved))
}

pub struct Direct {
    client: Client,
    endpoint: Url,
    max_bytes: u64,
}

impl Direct {
    /// Safe-by-default constructor backed by `DirectPolicy` (disabled unless explicitly opted in).
    pub fn with_policy(
        endpoint: Url,
        policy: &DirectPolicy,
        root: Option<reqwest::Certificate>,
    ) -> Result<Self> {
        let (host, pinned_addrs) = resolve_and_validate(&endpoint, policy)?;
        let mut builder = Client::builder()
            .no_proxy()
            .https_only(true)
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .timeout(policy.timeout)
            .resolve_to_addrs(&host, &pinned_addrs);
        if let Some(cert) = root {
            builder = builder.add_root_certificate(cert);
        }
        Ok(Self {
            client: builder.build()?,
            endpoint,
            max_bytes: policy.max_bytes.min(MAX),
        })
    }

    /// Standalone constructor using strict non-loopback `DirectPolicy`.
    pub fn new(endpoint: Url, root: Option<reqwest::Certificate>) -> Result<Self> {
        let host = endpoint
            .host_str()
            .map(normalize_host)
            .context(Error::Denied)?;
        let policy = DirectPolicy {
            enabled: true,
            allowed_hosts: vec![host],
            timeout: Duration::from_secs(10),
            max_bytes: MAX,
            allow_loopback_for_tests: false,
        };
        Self::with_policy(endpoint, &policy, root)
    }

    /// Standalone host outbox. The version and SHA come from a trusted inventory.
    /// Try an immutable, verified local copy first, including after restart.
    pub fn acquire(
        &self,
        dir: &Path,
        cmd: &HostCommand,
        etag: &str,
        mut allowed: impl FnMut() -> Result<()>,
    ) -> Result<Vec<u8>> {
        cmd.validate()?;
        allowed()?;
        let key = hash(serde_json::json!([self.endpoint.as_str(), etag, cmd]).to_string());
        let path = dir.join(key);
        if !path.try_exists()? {
            let bytes = self.fetch(etag, &mut allowed)?;
            ensure!(
                bytes.len() as u64 == cmd.bytes && hash(&bytes) == cmd.sha,
                "changed"
            );
            let tmp = dir.join(crate::nonce()?);
            crate::record(&tmp, &bytes)?;
            let result = allowed().and_then(|_| match std::fs::hard_link(&tmp, &path) {
                Ok(()) => Ok(()),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => Ok(()),
                Err(e) => Err(e.into()),
            });
            std::fs::remove_file(tmp)?;
            result?;
            std::fs::File::open(dir)?.sync_all()?;
        }
        let mut bytes = Vec::new();
        std::fs::File::options()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(path)?
            .take(self.max_bytes + 1)
            .read_to_end(&mut bytes)?;
        ensure!(
            bytes.len() as u64 == cmd.bytes && hash(&bytes) == cmd.sha,
            Error::Corrupt
        );
        allowed()?;
        Ok(bytes)
    }

    // A partial response is discarded. Resume by re-reading the same strong validator.
    pub fn fetch(&self, etag: &str, mut allowed: impl FnMut() -> Result<()>) -> Result<Vec<u8>> {
        validate_etag(etag)?;
        allowed()?;
        let mut r = self
            .client
            .get(self.endpoint.clone())
            .header(IF_MATCH, etag)
            .header(ACCEPT_ENCODING, "identity")
            .send()
            .map_err(|_| anyhow::anyhow!(Error::Unavailable))?;
        ensure!(
            r.status() == 200 && r.headers().get(ETAG).is_some_and(|v| v == etag),
            "changed"
        );
        let n = r.content_length().context("missing length")?;
        ensure!(n <= self.max_bytes, Error::Limit);
        let mut bytes = Vec::with_capacity(n as usize);
        let mut buf = vec![0; 65536];
        loop {
            allowed()?;
            let got = r.read(&mut buf).map_err(|_| anyhow::anyhow!("partial"))?;
            if got == 0 {
                break;
            }
            ensure!(bytes.len() + got <= n as usize, Error::Limit);
            bytes.extend_from_slice(&buf[..got]);
        }
        ensure!(bytes.len() == n as usize, "partial");
        allowed()?;
        Ok(bytes)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{io::Write, net::TcpListener, sync::Arc};

    #[test]
    fn nt01_rejects_ssrf_and_disabled_opt_in() -> Result<()> {
        let url: Url = "https://93.184.216.34/doc".parse()?;
        assert_eq!(
            Error::from_anyhow(
                &Direct::with_policy(url, &DirectPolicy::default(), None)
                    .err()
                    .unwrap()
            ),
            Some(Error::Denied)
        );
        for bad_url in [
            "https://127.0.0.1:443/doc",
            "https://169.254.169.254/latest/meta-data",
            "https://[::ffff:127.0.0.1]/doc",
            "https://allowed.example./doc",
            "http://93.184.216.34/doc",
        ] {
            let err = Direct::new(bad_url.parse()?, None).err().unwrap();
            assert_eq!(Error::from_anyhow(&err), Some(Error::Denied), "{bad_url}");
        }
        Ok(())
    }

    #[test]
    #[allow(deprecated, reason = "loopback fixture matches reqwest ring backend")]
    fn loopback_tls_nt02_identity_encoding() -> Result<()> {
        let keys = rcgen::generate_simple_self_signed(vec!["127.0.0.1".into()])?;
        let root = reqwest::Certificate::from_der(keys.cert.der())?;
        let server = Arc::new(
            rustls::ServerConfig::builder_with_provider(Arc::new(
                rustls::crypto::ring::default_provider(),
            ))
            .with_safe_default_protocol_versions()?
            .with_no_client_auth()
            .with_single_cert(
                vec![keys.cert.der().clone()],
                rustls::pki_types::PrivatePkcs8KeyDer::from(keys.signing_key.serialize_der())
                    .into(),
            )?,
        );
        let listener = TcpListener::bind("127.0.0.1:0")?;
        let endpoint: Url = format!("https://{}/doc", listener.local_addr()?).parse()?;
        let test_policy = DirectPolicy {
            enabled: true,
            allowed_hosts: vec!["127.0.0.1".into()],
            timeout: Duration::from_secs(10),
            max_bytes: MAX,
            allow_loopback_for_tests: true,
        };
        let adapter = Direct::with_policy(endpoint.clone(), &test_policy, Some(root.clone()))?;
        let handle = std::thread::spawn(move || -> Result<()> {
            let (s, _) = listener.accept()?;
            let mut failed =
                rustls::StreamOwned::new(rustls::ServerConnection::new(server.clone())?, s);
            assert!(failed.read(&mut [0; 512]).is_err());
            for (status, tag, len, body) in [
                (307, 1, 0, ""),
                (200, 2, 1, "x"),
                (200, 1, 3, "x"),
                (200, 1, MAX + 1, ""),
                (200, 1, 2, "ok"),
                (200, 1, 2, "ok"),
            ] {
                let (s, _) = listener.accept()?;
                let mut stream =
                    rustls::StreamOwned::new(rustls::ServerConnection::new(server.clone())?, s);
                let mut req = vec![0; 4096];
                let n = stream.read(&mut req)?;
                let msg = std::str::from_utf8(&req[..n])?.to_ascii_lowercase();
                ensure!(
                    msg.starts_with("get /doc ")
                        && msg.contains("if-match: \"1\"")
                        && msg.contains("accept-encoding: identity"),
                    "request"
                );
                write!(
                    stream,
                    "HTTP/1.1 {status} test\r\nLocation: /other\r\nETag: \"{tag}\"\r\nContent-Length: {len}\r\nConnection: close\r\n\r\n{body}"
                )?;
                stream.flush()?;
            }
            Ok(())
        });
        assert!(
            Direct::with_policy(endpoint.clone(), &test_policy, None)?
                .fetch(r#""1""#, || Ok(()))
                .is_err()
        );
        for why in ["changed", "changed", "partial", "Limit"] {
            assert_eq!(
                adapter.fetch("\"1\"", || Ok(())).unwrap_err().to_string(),
                why
            );
        }
        let mut checks = 0;
        assert!(
            adapter
                .fetch("\"1\"", || {
                    checks += 1;
                    ensure!(checks <= 2, Error::Denied);
                    Ok(())
                })
                .is_err()
        );
        let dir = tempfile::tempdir()?;
        let cmd: HostCommand =
            serde_json::from_value(serde_json::json!({"v":1,"delivery_key":"one",
        "external":{"kind":"document","object_key":"0042","version_key":"99","occurrence":"direct"},
        "version_no":1,"origin":[],"acl":"acl","bytes":2,"sha":hash("ok")}))?;
        assert_eq!(
            adapter.acquire(dir.path(), &cmd, r#""1""#, || Ok(()))?,
            b"ok"
        );
        handle.join().unwrap()?;
        let restarted = Direct::with_policy(endpoint, &test_policy, Some(root))?;
        assert!(restarted.fetch(r#""1""#, || Ok(())).is_err());
        assert_eq!(
            restarted.acquire(dir.path(), &cmd, r#""1""#, || Ok(()))?,
            b"ok"
        );
        assert!(
            restarted
                .acquire(dir.path(), &cmd, r#""1""#, || anyhow::bail!("revoked"))
                .is_err()
        );
        assert!(
            restarted
                .acquire(dir.path(), &cmd, r#""2""#, || Ok(()))
                .is_err()
        );
        Ok(())
    }
}
