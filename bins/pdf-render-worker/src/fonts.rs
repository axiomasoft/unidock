//! Zero-filesystem font provider contract for `FPDF_SetSystemFontInfo` and embedded fallback fonts.
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct FontFallbackEntry {
    pub family: String,
    pub scripts: Vec<String>,
    pub embedded: bool,
    pub source: String,
}

/// Zero-FS custom font provider descriptor used by both the `hayro` backend and the
/// static `libpdfium.a` `FPDF_SetSystemFontInfo` integration contract.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PdfiumCustomFontProvider {
    pub name: String,
    pub zero_fs_syscalls: bool,
    pub fontconfig_disabled: bool,
    pub entries: Vec<FontFallbackEntry>,
}

impl PdfiumCustomFontProvider {
    pub fn embedded_default() -> Self {
        Self {
            name: "unidock-zero-fs-font-provider/1".into(),
            zero_fs_syscalls: true,
            fontconfig_disabled: true,
            entries: vec![
                FontFallbackEntry {
                    family: "Liberation Sans / DejaVu Sans".into(),
                    scripts: vec!["latin".into(), "cyrillic".into()],
                    embedded: true,
                    source: "in-memory-fallback".into(),
                },
                FontFallbackEntry {
                    family: "Liberation Serif / DejaVu Serif".into(),
                    scripts: vec!["latin".into(), "cyrillic".into()],
                    embedded: true,
                    source: "in-memory-fallback".into(),
                },
                FontFallbackEntry {
                    family: "Liberation Mono / DejaVu Sans Mono".into(),
                    scripts: vec!["latin".into(), "cyrillic".into()],
                    embedded: true,
                    source: "in-memory-fallback".into(),
                },
            ],
        }
    }

    pub fn resolve_family(&self, requested: &str) -> &FontFallbackEntry {
        let lower = requested.to_ascii_lowercase();
        if lower.contains("mono") || lower.contains("courier") {
            &self.entries[2]
        } else if lower.contains("serif") || lower.contains("times") {
            &self.entries[1]
        } else {
            &self.entries[0]
        }
    }

    pub fn describe(&self) -> Value {
        json!({
            "name": self.name,
            "zero_fs_syscalls": self.zero_fs_syscalls,
            "fontconfig_disabled": self.fontconfig_disabled,
            "entries": self.entries,
        })
    }
}
