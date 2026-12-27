//! Log-line redaction for Biscuit wire tokens and query parameters.

/// Scrubs any `bsct1.<hex>` capability tokens or `biscuit=<val>` parameters from log lines.
pub fn redact_biscuit_tokens(line: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut rest = line;
    while let Some(pos) = rest.find("bsct1.") {
        out.push_str(&rest[..pos]);
        out.push_str("[REDACTED]");
        let after = &rest[pos + "bsct1.".len()..];
        let skip = after
            .bytes()
            .take_while(|b| b.is_ascii_hexdigit() || *b == b'-' || *b == b'_')
            .count();
        rest = &after[skip..];
    }
    out.push_str(rest);
    if !out.contains("biscuit=") {
        return out;
    }
    let mut final_out = String::with_capacity(out.len());
    let mut r = out.as_str();
    while let Some(pos) = r.find("biscuit=") {
        final_out.push_str(&r[..pos + "biscuit=".len()]);
        final_out.push_str("[REDACTED]");
        let after = &r[pos + "biscuit=".len()..];
        let skip = after
            .bytes()
            .take_while(|b| !b.is_ascii_whitespace() && *b != b'&' && *b != b';' && *b != b',')
            .count();
        r = &after[skip..];
    }
    final_out.push_str(r);
    final_out
}
