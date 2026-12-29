//! Independent desktop GUI client for `unidock` built on `cpui`.
//! Communicates exclusively via `/v1/review/*` and `/v1/control/*` over loopback HTTP or Unix socket.
#![forbid(unsafe_code)]

pub mod api;
pub mod app;
pub mod original_opener;
pub mod settings;
pub mod spreadsheet;
pub mod state;
pub mod views;

use cpui::{FontSet, FontSpec};

/// Preferred Cyrillic-capable system font stack with graceful fontconfig fallback.
pub fn cyrillic_font_set() -> FontSet {
    let mut fonts = FontSet::default();
    fonts.ui = vec![
        FontSpec::Name("Noto Sans".into()),
        FontSpec::Name("DejaVu Sans".into()),
        FontSpec::Name("Liberation Sans".into()),
    ];
    fonts.mono = vec![
        FontSpec::Name("DejaVu Sans Mono".into()),
        FontSpec::Name("Noto Sans Mono".into()),
        FontSpec::Name("Liberation Mono".into()),
    ];
    fonts
}

#[cfg(test)]
mod tests {
    use super::*;
    use cpui::{App, Offscreen, Ui};

    struct CyrillicProbe;

    impl App for CyrillicProbe {
        fn ui(&mut self, ui: &mut Ui<'_>) {
            ui.column().p(12).gap(6).children(|ui| {
                ui.heading("Сверка эталонов · unidock Studio");
                ui.text("Утвердить эталон (gold_verified) · PDF: 0 / 13");
            });
        }
    }

    #[test]
    fn renders_cyrillic_text_offscreen_without_error() {
        let mut target = Offscreen::with_fonts(640.0, 120.0, 1.0, &cyrillic_font_set())
            .expect("offscreen renderer with Cyrillic font set");
        let mut ctx = cpui::Context::new(cpui::Theme::dark());
        let mut app = CyrillicProbe;
        let _ = ctx.frame(&mut target, &mut app);
        let snap = target.snapshot();
        assert!(!snap.pixels.is_empty());
        let first = snap.pixels[0];
        let non_uniform = snap.pixels.iter().any(|&px| px != first);
        assert!(non_uniform, "rendered Cyrillic frame must not be blank");
    }
}
