use anyhow::{Result, bail, ensure};
use fasynthes_model::Error;
use quick_xml::{NsReader, XmlVersion, events::Event, name::ResolveResult};
use serde_json::Value;
pub const MAIN: &str = "http://schemas.openxmlformats.org/spreadsheetml/2006/main";
pub enum Token<'a> {
    Start(&'a str, Value),
    End(&'a str),
    Text(String),
}
pub fn scan(
    bytes: &[u8],
    namespace: &str,
    root: &str,
    mut visit: impl FnMut(Token, usize) -> Result<()>,
) -> Result<()> {
    walk(
        bytes,
        |ns, t, pos| match t {
            Token::Start(tag, attrs) if ns != namespace => visit(
                Token::Start(
                    "",
                    serde_json::json!({"namespace":ns,"local":tag,"attributes":attrs}),
                ),
                pos,
            ),
            Token::End(_) if ns != namespace => visit(Token::End(""), pos),
            _ => visit(t, pos),
        },
        Some((namespace, root)),
    )
}
fn uri<'a>(ns: ResolveResult<'a>) -> Result<&'a str> {
    match ns {
        ResolveResult::Bound(n) => Ok(n.0),
        ResolveResult::Unbound => Ok(""),
        _ => bail!("namespace"),
    }
}
pub fn walk(
    bytes: &[u8],
    mut visit: impl FnMut(&str, Token, usize) -> Result<()>,
    root: Option<(&str, &str)>,
) -> Result<()> {
    let raw = std::str::from_utf8(bytes)?;
    // quick-xml consumes the BOM before reporting offsets. Addresses use original bytes.
    let xml = raw.strip_prefix('\u{feff}').unwrap_or(raw);
    let base = raw.len() - xml.len();
    let mut reader = NsReader::from_str(xml);
    reader.config_mut().expand_empty_elements = true;
    let mut depth = 0;
    let mut seen = false;
    loop {
        let offset = base + reader.buffer_position() as usize;
        let (ns, ev) = reader.read_resolved_event()?;
        match ev {
            Event::Start(e) => {
                let name = e.local_name();
                let tag = name.as_ref();
                let namespace = uri(ns)?.to_owned();
                let ns = namespace.as_str();
                if depth == 0 {
                    ensure!(!seen && root.is_none_or(|r| r == (ns, tag)), "root");
                    seen = true;
                }
                depth += 1;
                ensure!(depth <= 64, Error::Limit);
                let mut attrs = serde_json::Map::new();
                for attr in e.attributes() {
                    let a = attr?;
                    ensure!(attrs.len() < 128, Error::Limit);
                    let key = if a.key.0.starts_with("xmlns") {
                        a.key.0.to_owned()
                    } else {
                        let (scope, name) = reader.resolver().resolve_attribute(a.key);
                        match uri(scope)? {
                            "" => a.key.0.to_owned(),
                            "http://schemas.openxmlformats.org/officeDocument/2006/relationships" =>
                            {
                                format!("r:{}", name.as_ref())
                            }
                            "http://schemas.openxmlformats.org/wordprocessingml/2006/main" => {
                                format!("w:{}", name.as_ref())
                            }
                            other => format!("{{{other}}}{}", name.as_ref()),
                        }
                    };
                    ensure!(!attrs.contains_key(&key), "duplicate attribute");
                    attrs.insert(
                        key,
                        Value::String(a.normalized_value(XmlVersion::Explicit1_0)?.into_owned()),
                    );
                }
                visit(ns, Token::Start(tag, Value::Object(attrs)), offset)?;
            }
            Event::End(e) => {
                ensure!(depth > 0, "xml");
                depth -= 1;
                let namespace = uri(ns)?.to_owned();
                visit(
                    &namespace,
                    Token::End(e.local_name().as_ref()),
                    base + reader.buffer_position() as usize,
                )?;
            }
            Event::Text(t) => {
                let text = t.xml10_content();
                ensure!(depth > 0 || text.trim().is_empty(), "xml");
                visit("", Token::Text(text.into_owned()), offset)?;
            }
            Event::CData(t) => {
                ensure!(depth > 0, "xml");
                visit("", Token::Text(t.xml10_content().into_owned()), offset)?
            }
            Event::GeneralRef(t) => {
                ensure!(depth > 0, "xml");
                let s = quick_xml::escape::unescape(&format!("&{};", t.into_inner()))?.into_owned();
                visit("", Token::Text(s), offset)?;
            }
            Event::DocType(_) | Event::PI(_) => bail!(Error::Ambiguous),
            Event::Eof => break,
            _ => {}
        }
        ensure!(
            base + reader.buffer_position() as usize - offset <= 4 * 1048576,
            Error::Limit
        );
    }
    ensure!(depth == 0 && seen, "xml");
    Ok(())
}
