#![forbid(unsafe_code)]
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::io::{Read, Write};
use unidock_model::*;

pub fn limits() -> Value {
    json!({"read_bytes":MAX,"expanded":EXPANDED,"entries":256,"rss":RSS,"cpu_ms":30000,"wall_ms":30000})
}
pub const ALL: &[&str] = &[
    "xlsx",
    "xlsm",
    "xlsb",
    "ods",
    "docx",
    "xls",
    "doc",
    "rtf",
    "xml",
    "txt",
    "gsfx",
    #[cfg(feature = "pdf")]
    "pdf",
];
pub fn manifest(binary: &str) -> Value {
    descriptor(binary, ALL)
}
pub fn descriptor(binary: &str, formats: &[&str]) -> Value {
    let mut handlers = vec![];
    if formats.contains(&"xlsx") {
        handlers.extend(["archive", "markup", "opc"]);
    }
    handlers.extend_from_slice(formats);
    let mut requires = json!({});
    if formats.contains(&"xlsx") {
        requires["opc"] = json!(["archive", "markup"]);
        for fmt in formats
            .iter()
            .filter(|x| matches!(**x, "xlsx" | "xlsm" | "docx"))
        {
            requires[*fmt] = json!(["opc", "markup"]);
        }
    }
    if formats.contains(&"xml") {
        requires["xml"] = json!(["markup"]);
        requires["gsfx"] = json!(["archive", "markup"]);
    }
    if formats.contains(&"ods") {
        requires["ods"] = json!(["archive", "markup"]);
    }
    if formats.contains(&"xlsb") {
        requires["xlsb"] = json!(["archive", "markup"]);
    }
    json!({"protocol":"reader/1","network":false,"binary_sha":binary,"limits":limits(),
 "handlers":handlers,"formats":formats,"abi":1,"scratch":EXPANDED,
 "requires":requires,
 "stream":hash(include_bytes!("../../../schemas/reader/v1/stream.json")),
 "probe":hash(include_bytes!("../../../schemas/reader/v1/probe.json")),
 "cell":hash(include_bytes!("../../../schemas/v1/cell.json"))})
}
pub fn hello(binary: &str, nonce: &str) -> Value {
    handshake(manifest(binary), nonce)
}
pub fn handshake(m: Value, nonce: &str) -> Value {
    json!({"op":"hello","nonce":nonce,"spec":hash(m.to_string()),"manifest":m})
}
pub fn write(w: &mut impl Write, v: &Value) -> Result<()> {
    let raw = serde_json::to_vec(v)?;
    ensure!(raw.len() <= 1048576, "Limit");
    w.write_all(&(raw.len() as u32).to_be_bytes())?;
    w.write_all(&raw)?;
    w.flush()?;
    Ok(())
}
pub fn read(r: &mut impl Read) -> Result<Value> {
    let mut n = [0; 4];
    r.read_exact(&mut n)?;
    let len = u32::from_be_bytes(n);
    ensure!((1..=1048576).contains(&len), "Limit");
    let mut buf = vec![0; len as usize];
    r.read_exact(&mut buf)?;
    let v: Value = serde_json::from_slice(&buf)?;
    ensure!(
        serde_json::to_vec(&v)? == buf,
        "noncanonical or duplicate field"
    );
    Ok(v)
}
pub trait Reader {
    fn probe(&self, input: &[u8]) -> Result<Value>;
    fn visit(&self, input: &[u8], emit: &mut dyn FnMut(Value) -> Result<()>) -> Result<Value>;
}

pub fn validate_manifest(m: &Value) -> Result<()> {
    let binary = m["binary_sha"]
        .as_str()
        .ok_or_else(|| anyhow::anyhow!("binary"))?;
    let list = m["formats"]
        .as_array()
        .ok_or_else(|| anyhow::anyhow!("formats"))?;
    let mut formats = vec![];
    for fmt in list {
        let name = fmt.as_str().ok_or_else(|| anyhow::anyhow!("format"))?;
        ensure!(ALL.contains(&name) && !formats.contains(&name), "conflict");
        formats.push(name);
    }
    ensure!(
        binary.len() == 64
            && binary.bytes().all(|b| b.is_ascii_hexdigit())
            && (matches!(formats.as_slice(), [] | ["xlsx", "xlsm"]) || formats == ALL),
        "profile"
    );
    ensure!(descriptor(binary, &formats) == *m, "SchemaMismatch");
    Ok(())
}
