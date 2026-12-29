//! Settings page with persistent interface theme selection.

use cpui::Ui;

use crate::settings::{ThemePreference, save_default_settings};
use crate::state::AppState;
use crate::views::palette::studio_palette;
use crate::views::pill;

pub fn draw_settings_view(ui: &mut Ui<'_>, state: &mut AppState) {
    let p = studio_palette(ui.theme());
    let mut next_theme = state.settings.theme;

    ui.scroll().fill().p(24).gap(16).children(|ui| {
        ui.column().w(720).gap(16).children(|ui| {
            ui.column().gap(4).children(|ui| {
                ui.heading("Настройки").text_size(20);
                ui.text("Параметры интерфейса сохраняются локально и применяются при следующем запуске.")
                    .text_size(12)
                    .muted();
            });

            ui.card().w_fill().p(16).gap(12).children(|ui| {
                ui.heading("Оформление").text_size(15);
                ui.row().w_fill().gap(12).items_center().children(|ui| {
                    ui.text("Тема интерфейса").text_size(13);
                    ui.spacer();
                    ui.segmented(&mut next_theme).children(|g| {
                        for pref in ThemePreference::ALL {
                            g.item(pref, pref.label_ru());
                        }
                    });
                });

                let path_hint = match state.settings_path.as_deref() {
                    Some(path) => format!("Файл настроек: {}", path.display()),
                    None => "Файл настроек: каталог конфигурации не задан (HOME/XDG_CONFIG_HOME)".into(),
                };
                ui.text(path_hint).text_size(11).muted();
            });

            ui.card().w_fill().p(16).gap(10).children(|ui| {
                ui.heading("Предпросмотр палитры").text_size(14);
                ui.text("Уведомления об успехе и ошибках показываются всплывающими тостами в правом нижнем углу.")
                    .text_size(12)
                    .muted();
                ui.flow().gap(8).items_center().children(|ui| {
                    pill(ui, "Эталон", p.ok_bg, p.ok_fg);
                    pill(ui, "Ждёт проверки", p.neutral_bg, p.neutral_fg);
                    pill(ui, "На разборе", p.err_bg, p.err_fg);
                    pill(ui, "Предупреждение", p.warn_bg, p.warn_fg);
                    pill(ui, "Скрытый блок", p.purple_bg, p.purple_fg);
                    pill(ui, "Число / код", p.info_bg, p.info_fg);
                });
                ui.flow().gap(8).children(|ui| {
                    if ui.button("Проверить уведомление").small().outline().clicked() {
                        state.set_info("Пример уведомления — скроется автоматически");
                    }
                    if ui.button("Проверить ошибку").small().outline().clicked() {
                        state.set_error("Пример ошибки — скроется автоматически");
                    }
                });
            });
        });
    });

    if next_theme != state.settings.theme {
        state.settings.theme = next_theme;
        ui.set_appearance(next_theme.to_appearance());
        match save_default_settings(state.settings_path.as_deref(), &state.settings) {
            Ok(()) => state.set_info(format!("Тема «{}» сохранена", next_theme.label_ru())),
            Err(e) => state.set_error(format!("Не удалось сохранить настройки: {e}")),
        }
    }
}
