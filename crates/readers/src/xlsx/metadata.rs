//! Streaming parser for `xl/metadata.xml` (`XLDAPR` dynamic array metadata).

use crate::markup::{MAIN, Token, scan};
use anyhow::Result;
use serde_json::Value;
use std::collections::HashSet;

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct DynamicArrayProp {
    pub dynamic: bool,
    pub collapsed: bool,
}

#[derive(Debug, Clone, Default)]
pub struct CellMetadataIndex {
    /// 1-based `cm` indices that resolve to an `XLDAPR` dynamic array entry.
    dynamic_cm: HashSet<usize>,
    /// Detailed flags keyed by 1-based `cm` index.
    props: Vec<(usize, DynamicArrayProp)>,
}

impl CellMetadataIndex {
    pub fn is_empty(&self) -> bool {
        self.dynamic_cm.is_empty()
    }

    pub fn is_dynamic_array(&self, cm_1based: usize) -> bool {
        self.dynamic_cm.contains(&cm_1based)
    }

    #[cfg_attr(not(test), allow(dead_code))]
    pub fn properties(&self, cm_1based: usize) -> Option<&DynamicArrayProp> {
        self.props
            .iter()
            .find(|(idx, _)| *idx == cm_1based)
            .map(|(_, p)| p)
    }
}

fn attr_flag(v: &Value) -> bool {
    matches!(v.as_str(), Some("1" | "true"))
}

/// Parses `xl/metadata.xml` without DOM expansion.
pub fn parse_metadata(bytes: &[u8]) -> Result<CellMetadataIndex> {
    let mut xldapr_type_idx: Option<usize> = None;
    let mut current_type_ord = 0usize;
    let mut in_future_xldapr = false;
    let mut xldapr_props: Vec<DynamicArrayProp> = Vec::new();
    let mut in_cell_metadata = false;
    let mut current_bk = 0usize;
    let mut index = CellMetadataIndex::default();

    scan(bytes, MAIN, "metadata", |tok, _| {
        match tok {
            Token::Start("metadataType", a) => {
                current_type_ord += 1;
                if a["name"].as_str() == Some("XLDAPR") {
                    xldapr_type_idx = Some(current_type_ord);
                }
            }
            Token::Start("futureMetadata", a) => {
                in_future_xldapr = a["name"].as_str() == Some("XLDAPR");
            }
            Token::End("futureMetadata") => {
                in_future_xldapr = false;
            }
            Token::Start("dynamicArrayProperties", a) if in_future_xldapr => {
                xldapr_props.push(DynamicArrayProp {
                    dynamic: attr_flag(&a["fDynamic"]),
                    collapsed: attr_flag(&a["fCollapsed"]),
                });
            }
            Token::Start("cellMetadata", _) => {
                in_cell_metadata = true;
                current_bk = 0;
            }
            Token::End("cellMetadata") => {
                in_cell_metadata = false;
            }
            Token::Start("bk", _) if in_cell_metadata => {
                current_bk += 1;
            }
            Token::Start("rc", a) if in_cell_metadata && current_bk > 0 => {
                let t = a["t"].as_str().and_then(|s| s.parse::<usize>().ok());
                let v = a["v"].as_str().and_then(|s| s.parse::<usize>().ok());
                if let (Some(t_idx), Some(v_idx)) = (t, v)
                    && xldapr_type_idx == Some(t_idx)
                    && let Some(prop) = xldapr_props.get(v_idx)
                    && prop.dynamic
                {
                    index.dynamic_cm.insert(current_bk);
                    index.props.push((current_bk, prop.clone()));
                }
            }
            // Support namespaced `xda:dynamicArrayProperties` forwarded by `scan`.
            Token::Start("", a) if in_future_xldapr => {
                if a["local"].as_str() == Some("dynamicArrayProperties") {
                    let attrs = &a["attributes"];
                    xldapr_props.push(DynamicArrayProp {
                        dynamic: attr_flag(&attrs["fDynamic"]),
                        collapsed: attr_flag(&attrs["fCollapsed"]),
                    });
                }
            }
            _ => {}
        }
        Ok(())
    })?;
    Ok(index)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_xldapr_dynamic_array_cm_index() -> Result<()> {
        let xml = concat!(
            r#"<metadata xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" "#,
            r#"xmlns:xda="http://schemas.microsoft.com/office/spreadsheetml/2017/dynamicarray">"#,
            r#"<metadataTypes count="1"><metadataType name="XLDAPR" minSupportedVersion="120000" copy="1" pasteAll="1"/></metadataTypes>"#,
            r#"<futureMetadata name="XLDAPR" count="2">"#,
            r#"<bk><extLst><ext><xda:dynamicArrayProperties fDynamic="1" fCollapsed="0"/></ext></extLst></bk>"#,
            r#"<bk><extLst><ext><xda:dynamicArrayProperties fDynamic="0" fCollapsed="1"/></ext></extLst></bk>"#,
            r#"</futureMetadata>"#,
            r#"<cellMetadata count="2"><bk><rc t="1" v="0"/></bk><bk><rc t="1" v="1"/></bk></cellMetadata>"#,
            r#"</metadata>"#,
        );
        let idx = parse_metadata(xml.as_bytes())?;
        assert!(idx.is_dynamic_array(1));
        assert_eq!(idx.properties(1).unwrap().collapsed, false);
        assert!(!idx.is_dynamic_array(2));
        assert!(!idx.is_dynamic_array(3));
        Ok(())
    }
}
