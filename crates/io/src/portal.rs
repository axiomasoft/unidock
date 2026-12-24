//! Explicit standalone adapter. Endpoint and trust root come only from the operator.
use anyhow::{Context, Result, ensure};
use fasynthes_model::MAX;
use reqwest::{
    Url,
    blocking::Client,
    header::{ETAG, IF_MATCH},
};
use std::{io::Read, time::Duration};

pub struct Direct {
    client: Client,
    endpoint: Url,
}
impl Direct {
    pub fn new(endpoint: Url, root: Option<reqwest::Certificate>) -> Result<Self> {
        ensure!(
            endpoint.scheme() == "https"
                && endpoint.username().is_empty()
                && endpoint.password().is_none()
                && endpoint.fragment().is_none(),
            "endpoint"
        );
        let mut builder = Client::builder()
            .no_proxy()
            .https_only(true)
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .timeout(Duration::from_secs(10));
        if let Some(cert) = root {
            builder = builder.add_root_certificate(cert)
        }
        Ok(Self {
            client: builder.build()?,
            endpoint,
        })
    }
    // A partial response is discarded. Resume by re-reading the same strong validator.
    pub fn fetch(&self, etag: &str, mut allowed: impl FnMut() -> Result<()>) -> Result<Vec<u8>> {
        ensure!(
            etag.len() >= 2
                && etag.starts_with('"')
                && etag.ends_with('"')
                && !etag[1..etag.len() - 1].contains('"'),
            "validator"
        );
        allowed()?;
        let mut r = self
            .client
            .get(self.endpoint.clone())
            .header(IF_MATCH, etag)
            .send()
            .map_err(|_| anyhow::anyhow!("Unavailable"))?;
        ensure!(
            r.status() == 200 && r.headers().get(ETAG).is_some_and(|v| v == etag),
            "changed"
        );
        let n = r.content_length().context("missing length")?;
        ensure!(n <= MAX, "Limit");
        let mut bytes = Vec::with_capacity(n as usize);
        let mut buf = vec![0; 65536];
        loop {
            allowed()?;
            let got = r.read(&mut buf).map_err(|_| anyhow::anyhow!("partial"))?;
            if got == 0 {
                break;
            }
            ensure!(bytes.len() + got <= n as usize, "Limit");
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
    #[allow(deprecated, reason = "loopback fixture matches reqwest ring backend")]
    fn loopback_tls() -> Result<()> {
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
        let adapter = Direct::new(
            format!("https://{}/doc", listener.local_addr()?).parse()?,
            Some(root),
        )?;
        let handle = std::thread::spawn(move || -> Result<()> {
            for (status, tag, len, body) in [
                (307, 1, 0, ""),
                (200, 2, 1, "x"),
                (200, 1, 3, "x"),
                (200, 1, 3000000, ""),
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
                    msg.starts_with("get /doc ") && msg.contains("if-match: \"1\""),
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
                    ensure!(checks <= 2, "Denied");
                    Ok(())
                })
                .is_err()
        );
        assert_eq!(adapter.fetch("\"1\"", || Ok(()))?, b"ok");
        handle.join().unwrap()
    }
}
