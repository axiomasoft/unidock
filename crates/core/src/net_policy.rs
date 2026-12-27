//! Pure SSRF and direct HTTP endpoint policy (D00, NT-01..NT-02). No network or filesystem I/O.
use anyhow::{Result, ensure};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::time::Duration;
use unidock_model::{Error, MAX};

/// Operator opt-in policy for direct HTTP acquisition (D00).
#[derive(Debug, Clone)]
pub struct DirectPolicy {
    pub enabled: bool,
    pub allowed_hosts: Vec<String>,
    pub timeout: Duration,
    pub max_bytes: u64,
    pub allow_loopback_for_tests: bool,
}

impl Default for DirectPolicy {
    fn default() -> Self {
        Self {
            enabled: false,
            allowed_hosts: Vec::new(),
            timeout: Duration::from_secs(10),
            max_bytes: MAX,
            allow_loopback_for_tests: false,
        }
    }
}

/// Returns true if `ip` belongs to a non-public, loopback, link-local, RFC 1918,
/// CGNAT, multicast, reserved, documentation, ULA, or IPv4-mapped/NAT64 non-public range.
pub fn is_forbidden_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => is_forbidden_ipv4(v4),
        IpAddr::V6(v6) => is_forbidden_ipv6(v6),
    }
}

pub fn is_forbidden_ipv4(ip: Ipv4Addr) -> bool {
    let [a, b, c, _] = ip.octets();
    // 0.0.0.0/8 (this network)
    a == 0
    // 10.0.0.0/8 (RFC 1918)
    || a == 10
    // 100.64.0.0/10 (CGNAT RFC 6598)
    || (a == 100 && (64..=127).contains(&b))
    // 127.0.0.0/8 (loopback)
    || a == 127
    // 169.254.0.0/16 (link-local / cloud metadata IMDS)
    || (a == 169 && b == 254)
    // 172.16.0.0/12 (RFC 1918)
    || (a == 172 && (16..=31).contains(&b))
    // 192.0.0.0/24 (IETF protocol assignments)
    || (a == 192 && b == 0 && c == 0)
    // 192.0.2.0/24 (TEST-NET-1)
    || (a == 192 && b == 0 && c == 2)
    // 192.168.0.0/16 (RFC 1918)
    || (a == 192 && b == 168)
    // 198.18.0.0/15 (benchmarking)
    || (a == 198 && (b == 18 || b == 19))
    // 198.51.100.0/24 (TEST-NET-2)
    || (a == 198 && b == 51 && c == 100)
    // 203.0.113.0/24 (TEST-NET-3)
    || (a == 203 && b == 0 && c == 113)
    // 224.0.0.0/4 (multicast) and 240.0.0.0/4 (reserved / broadcast)
    || a >= 224
}

pub fn is_forbidden_ipv6(ip: Ipv6Addr) -> bool {
    if let Some(mapped) = ip.to_ipv4_mapped() {
        return is_forbidden_ipv4(mapped);
    }
    let segs = ip.segments();
    ip.is_unspecified()
        || ip.is_loopback()
        // IPv4-compatible deprecated (::/96)
        || (segs[0..6] == [0, 0, 0, 0, 0, 0])
        // NAT64 well-known prefix (64:ff9b::/96) -> validate embedded IPv4
        || (segs[0] == 0x0064
            && segs[1] == 0xff9b
            && segs[2..6] == [0, 0, 0, 0]
            && is_forbidden_ipv4(Ipv4Addr::from([
                (segs[6] >> 8) as u8,
                segs[6] as u8,
                (segs[7] >> 8) as u8,
                segs[7] as u8,
            ])))
        // Unique local fc00::/7
        || (segs[0] & 0xfe00) == 0xfc00
        // Link-local fe80::/10
        || (segs[0] & 0xffc0) == 0xfe80
        // Deprecated site-local fec0::/10 (RFC 3879)
        || (segs[0] & 0xffc0) == 0xfec0
        // Multicast ff00::/8
        || (segs[0] & 0xff00) == 0xff00
        // Discard-only 100::/64 (RFC 6666)
        || segs[0..4] == [0x0100, 0, 0, 0]
        // Teredo tunneling 2001:0000::/32 (RFC 4380)
        || (segs[0] == 0x2001 && segs[1] == 0x0000)
        // Documentation 2001:db8::/32
        || (segs[0] == 0x2001 && segs[1] == 0x0db8)
        // 6to4 tunneling 2002::/16 (RFC 3056)
        || segs[0] == 0x2002
}

pub fn normalize_host(raw: &str) -> String {
    raw.trim()
        .trim_start_matches('[')
        .trim_end_matches(']')
        .trim_end_matches('.')
        .to_ascii_lowercase()
}

pub fn validate_endpoint_parts(
    scheme: &str,
    raw_host: Option<&str>,
    has_credentials: bool,
    has_fragment: bool,
    policy: &DirectPolicy,
) -> Result<String> {
    ensure!(policy.enabled, Error::Denied);
    ensure!(
        scheme == "https" && !has_credentials && !has_fragment,
        Error::Denied
    );
    let host = raw_host
        .map(normalize_host)
        .filter(|h| !h.is_empty())
        .ok_or_else(|| anyhow::anyhow!(Error::Denied))?;
    let allowed = policy
        .allowed_hosts
        .iter()
        .any(|h| normalize_host(h) == host);
    ensure!(allowed, Error::Denied);
    Ok(host)
}

pub fn validate_resolved_addrs(addrs: &[SocketAddr], policy: &DirectPolicy) -> Result<()> {
    ensure!(!addrs.is_empty(), Error::Unavailable);
    for addr in addrs {
        let ip = addr.ip();
        let loopback_allowed = policy.allow_loopback_for_tests && ip.is_loopback();
        if !loopback_allowed && is_forbidden_ip(ip) {
            anyhow::bail!(Error::Denied);
        }
    }
    Ok(())
}

pub fn validate_etag(etag: &str) -> Result<()> {
    ensure!(
        etag.len() >= 2
            && etag.starts_with('"')
            && etag.ends_with('"')
            && etag[1..etag.len() - 1]
                .bytes()
                .all(|b| b == 33 || (35..=126).contains(&b)),
        "validator"
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blocks_all_non_public_ip_ranges() {
        for forbidden in [
            "0.0.0.0",
            "10.0.0.1",
            "100.64.0.1",
            "100.127.255.254",
            "127.0.0.1",
            "169.254.169.254",
            "172.16.0.1",
            "172.31.255.255",
            "192.0.0.1",
            "192.0.2.1",
            "192.168.1.1",
            "198.18.0.1",
            "198.51.100.1",
            "203.0.113.1",
            "224.0.0.1",
            "240.0.0.1",
            "::",
            "::1",
            "fc00::1",
            "fd12:3456::1",
            "fe80::1",
            "ff02::1",
            "2001:db8::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:10.0.0.5",
            "::ffff:192.168.0.1",
            "::ffff:100.64.0.10",
            "64:ff9b::127.0.0.1",
            "64:ff9b::169.254.169.254",
            "2002::1",
            "2002:7f00:1::1",
            "2001:0::1",
            "2001:0:4136:e378:8000:63bf:3fff:fdd2",
            "fec0::1",
            "feff::1",
            "100::1",
            "100::ffff:ffff:ffff:ffff",
        ] {
            let ip: IpAddr = forbidden.parse().unwrap();
            assert!(is_forbidden_ip(ip), "expected forbidden IP: {forbidden}");
        }
        for public in [
            "1.1.1.1",
            "8.8.8.8",
            "93.184.216.34",
            "2606:2800:220:1:248:1893:25c8:1946",
            "2001:4860:4860::8888",
        ] {
            let ip: IpAddr = public.parse().unwrap();
            assert!(!is_forbidden_ip(ip), "expected public IP: {public}");
        }
    }

    #[test]
    fn enforces_opt_in_allowlist_and_etag() {
        let closed = DirectPolicy::default();
        assert_eq!(
            Error::from_anyhow(
                &validate_endpoint_parts("https", Some("example.com"), false, false, &closed)
                    .unwrap_err()
            ),
            Some(Error::Denied)
        );
        let open = DirectPolicy {
            enabled: true,
            allowed_hosts: vec!["EXAMPLE.com.".into()],
            ..DirectPolicy::default()
        };
        assert_eq!(
            validate_endpoint_parts("https", Some("example.com"), false, false, &open).unwrap(),
            "example.com"
        );
        assert!(validate_endpoint_parts("http", Some("example.com"), false, false, &open).is_err());
        assert!(validate_endpoint_parts("https", Some("other.com"), false, false, &open).is_err());
        assert!(validate_endpoint_parts("https", Some("example.com"), true, false, &open).is_err());
        assert!(validate_endpoint_parts("https", Some("example.com"), false, true, &open).is_err());
        assert!(validate_etag("\"abc\"").is_ok());
        assert!(validate_etag("abc").is_err());
        assert!(validate_etag("\"a b\"").is_err());
    }
}
