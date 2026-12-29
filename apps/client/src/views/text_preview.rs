//! Native left-pane preview for plain-text originals (`.txt`, `.csv`, `.xml`, `.json`, `.md`).

use cpui::{Color, Ui};

use crate::api::ReviewDocument;
use crate::state::{AppState, BackgroundWorker, WorkerCmd};
use crate::views::pill;

const LINES_PER_PAGE: usize = 200;
const LINE_NUM_WIDTH: u32 = 48;

const CP1251_80_BF: [char; 64] = [
    'Ђ', 'Ѓ', '‚', 'ѓ', '„', '…', '†', '‡', '€', '‰', 'Љ', '‹', 'Њ', 'Ќ', 'Ћ', 'Џ', 'ђ', '‘', '’',
    '“', '”', '•', '–', '—', '\u{FFFD}', '™', 'љ', '›', 'њ', 'ќ', 'ћ', 'џ', '\u{00A0}', 'Ў', 'ў',
    'Ј', '¤', 'Ґ', '¦', '§', 'Ё', '©', 'Є', '«', '¬', '\u{00AD}', '®', 'Ї', '°', '±', 'І', 'і',
    'ґ', 'µ', '¶', '·', 'ё', '№', 'є', '»', 'ј', 'Ѕ', 'ѕ', 'ї',
];

#[derive(Debug, Clone)]
pub struct OriginalTextPreview {
    pub format_ext: String,
    pub encoding_label: String,
    pub byte_len: usize,
    pub lines: Vec<String>,
}

/// Returns `true` for formats rendered natively as paginated text in the left pane.
pub fn is_plain_text_previewable(fmt: &str) -> bool {
    matches!(
        fmt.trim().to_ascii_lowercase().as_str(),
        "txt" | "csv" | "xml" | "json" | "md"
    )
}

fn decode_cp1251(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len());
    for &b in bytes {
        if b < 0x80 {
            out.push(b as char);
        } else if b < 0xC0 {
            out.push(CP1251_80_BF[(b - 0x80) as usize]);
        } else {
            let code = 0x0410u32 + (b - 0xC0) as u32;
            out.push(char::from_u32(code).unwrap_or('\u{FFFD}'));
        }
    }
    out
}

/// Decode raw bytes into a line-indexed preview (UTF-8 with BOM strip, fallback to Windows-1251).
pub fn parse_text_preview_bytes(bytes: &[u8], format_ext: &str) -> OriginalTextPreview {
    let byte_len = bytes.len();
    let (decoded, encoding_label) = match std::str::from_utf8(bytes) {
        Ok(s) => {
            let body = s.strip_prefix('\u{FEFF}').unwrap_or(s);
            (body.to_string(), "UTF-8")
        }
        Err(_) => (decode_cp1251(bytes), "Windows-1251"),
    };
    let lines: Vec<String> = decoded
        .split('\n')
        .map(|l| l.trim_end_matches('\r').to_string())
        .collect();
    OriginalTextPreview {
        format_ext: format_ext.trim().to_ascii_lowercase(),
        encoding_label: encoding_label.to_string(),
        byte_len,
        lines,
    }
}

pub fn draw_text_original_pane(
    ui: &mut Ui<'_>,
    doc: &ReviewDocument,
    viewer_name: &str,
    state: &mut AppState,
    worker: &BackgroundWorker,
) {
    let short_sha: String = doc.snapshot.source_sha.chars().take(16).collect();
    let fmt_upper = doc.format.to_uppercase();

    ui.column().fill().p(12).gap(10).children(|ui| {
        ui.flow()
            .w_fill()
            .px(12)
            .py(8)
            .gap(8)
            .items_center()
            .rounded(6)
            .bg(Color::hex(0x131C26))
            .border(1, Color::hex(0x283A4E))
            .children(|ui| {
                pill(
                    ui,
                    &format!("ОРИГИНАЛ · {fmt_upper}"),
                    Color::hex(0x162E42),
                    Color::hex(0x7DD3FC),
                );
                if let Some(pv) = state.orig_preview.text_preview.as_ref() {
                    ui.text(format_args!(
                        "{} · {} байт · строк: {} · SHA: {short_sha}…",
                        pv.encoding_label,
                        pv.byte_len,
                        pv.lines.len()
                    ))
                    .text_size(12)
                    .muted();
                } else {
                    ui.text(format_args!("SHA: {short_sha}…"))
                        .text_size(12)
                        .muted();
                }
            });

        if state.orig_preview.text_loading {
            ui.column().fill().center().children(|ui| {
                ui.text("Загружаем текст оригинала…").muted();
            });
            return;
        }

        if let Some(err) = state.orig_preview.text_error.clone() {
            ui.card().w_fill().p(14).gap(8).children(|ui| {
                ui.text("Не удалось загрузить текстовый оригинал")
                    .font_semibold()
                    .text_color(Color::hex(0xFCA5A5));
                ui.text(&err).text_size(12).muted();
                ui.flow().gap(8).children(|ui| {
                    if ui.button("Повторить").small().outline().clicked() {
                        state.orig_preview.text_loading = true;
                        state.orig_preview.text_error = None;
                        worker.send(WorkerCmd::LoadOriginalText {
                            doc_id: doc.doc_id.clone(),
                            format_ext: doc.format.clone(),
                        });
                    }
                    if ui
                        .button(format!("Открыть в {viewer_name}"))
                        .small()
                        .outline()
                        .disabled(!doc.has_original || state.opening_original)
                        .clicked()
                    {
                        state.request_open_original(worker);
                    }
                });
            });
            return;
        }

        let Some(pv) = state.orig_preview.text_preview.clone() else {
            ui.column().fill().center().gap(8).children(|ui| {
                ui.text("Текст оригинала ещё не загружен.").muted();
                if ui.button("Загрузить оригинал").small().primary().clicked() {
                    state.orig_preview.text_loading = true;
                    worker.send(WorkerCmd::LoadOriginalText {
                        doc_id: doc.doc_id.clone(),
                        format_ext: doc.format.clone(),
                    });
                }
            });
            return;
        };

        let total_lines = pv.lines.len();
        let total_pages = total_lines.div_ceil(LINES_PER_PAGE).max(1);
        if state.orig_preview.text_line_page >= total_pages {
            state.orig_preview.text_line_page = 0;
        }
        let start = state.orig_preview.text_line_page * LINES_PER_PAGE;
        let end = (start + LINES_PER_PAGE).min(total_lines);
        let mut copied_all = false;

        ui.flow().w_fill().gap(8).items_center().children(|ui| {
            if total_pages > 1 {
                if ui
                    .button("← Пред.")
                    .small()
                    .disabled(state.orig_preview.text_line_page == 0)
                    .clicked()
                {
                    state.orig_preview.text_line_page -= 1;
                }
                ui.text(format_args!(
                    "Строки {}–{} из {total_lines}",
                    start + 1,
                    end
                ))
                .text_size(11)
                .muted();
                if ui
                    .button("След. →")
                    .small()
                    .disabled(state.orig_preview.text_line_page + 1 >= total_pages)
                    .clicked()
                {
                    state.orig_preview.text_line_page += 1;
                }
            } else {
                ui.text(format_args!("Все строки: {total_lines}"))
                    .text_size(11)
                    .muted();
            }
            ui.spacer();
            if ui.button("Копировать всё").small().outline().clicked() {
                ui.copy_text(pv.lines.join("\n"));
                copied_all = true;
            }
        });
        if copied_all {
            state.set_info("Весь текст оригинала скопирован");
        }

        ui.scroll()
            .both_axes()
            .fill()
            .bg(Color::hex(0x0E1218))
            .border(1, Color::hex(0x283244))
            .rounded(4)
            .p(8)
            .children(|ui| {
                ui.column().gap(2).children(|ui| {
                    for (idx, line) in pv.lines[start..end].iter().enumerate() {
                        let lineno = start + idx + 1;
                        ui.row().gap(10).children(|ui| {
                            ui.row().w(LINE_NUM_WIDTH).children(|ui| {
                                ui.text(format_args!("{lineno}")).text_size(11).muted();
                            });
                            let shown = if line.is_empty() { " " } else { line.as_str() };
                            ui.text(shown)
                                .text_size(12)
                                .text_color(Color::hex(0xE2E8F0))
                                .selectable();
                        });
                    }
                });
            });
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn recognizes_plain_text_extensions() {
        for ext in ["txt", "TXT", "csv", "xml", "json", "md"] {
            assert!(is_plain_text_previewable(ext));
        }
        for ext in ["pdf", "xlsx", "docx", "rtf", "bin"] {
            assert!(!is_plain_text_previewable(ext));
        }
    }

    #[test]
    fn decodes_utf8_bom_and_splits_lines() {
        let raw = "\u{FEFF}Первая строка\r\nВторая строка\n".as_bytes();
        let pv = parse_text_preview_bytes(raw, "TXT");
        assert_eq!(pv.format_ext, "txt");
        assert_eq!(pv.encoding_label, "UTF-8");
        assert_eq!(pv.lines, vec!["Первая строка", "Вторая строка", ""]);
    }

    #[test]
    fn falls_back_to_windows_1251_for_legacy_cyrillic() {
        // "Привет №1" in Windows-1251
        let raw: &[u8] = &[0xCF, 0xF0, 0xE8, 0xE2, 0xE5, 0xF2, 0x20, 0xB9, 0x31];
        let pv = parse_text_preview_bytes(raw, "txt");
        assert_eq!(pv.encoding_label, "Windows-1251");
        assert_eq!(pv.lines, vec!["Привет №1"]);
    }
}
