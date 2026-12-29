//! Persistent user preferences for the desktop Review Studio (`studio-settings.json`).

use std::fs;
use std::path::{Path, PathBuf};

use cpui::Appearance;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ThemePreference {
    #[default]
    Dark,
    Light,
    System,
}

impl ThemePreference {
    pub const ALL: [ThemePreference; 3] = [Self::Dark, Self::Light, Self::System];

    pub fn to_appearance(self) -> Appearance {
        match self {
            Self::Dark => Appearance::Dark,
            Self::Light => Appearance::Light,
            Self::System => Appearance::System,
        }
    }

    pub fn label_ru(self) -> &'static str {
        match self {
            Self::Dark => "Тёмная",
            Self::Light => "Светлая",
            Self::System => "Системная",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Default, Serialize, Deserialize)]
pub struct StudioSettings {
    #[serde(default)]
    pub theme: ThemePreference,
}

/// Resolve `~/.config/unidock/studio-settings.json` (respecting absolute `XDG_CONFIG_HOME`).
pub fn default_settings_path() -> Option<PathBuf> {
    if let Ok(xdg) = std::env::var("XDG_CONFIG_HOME")
        && !xdg.is_empty()
    {
        let base = PathBuf::from(xdg);
        if base.is_absolute() {
            return Some(base.join("unidock").join("studio-settings.json"));
        }
    }
    if let Ok(home) = std::env::var("HOME")
        && !home.is_empty()
    {
        let base = PathBuf::from(home);
        if base.is_absolute() {
            return Some(
                base.join(".config")
                    .join("unidock")
                    .join("studio-settings.json"),
            );
        }
    }
    None
}

fn is_symlink(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .map(|m| m.file_type().is_symlink())
        .unwrap_or(false)
}

/// Load settings from `path`, falling back to defaults when missing, symlinked, or invalid.
pub fn load_settings(path: &Path) -> StudioSettings {
    if is_symlink(path) {
        return StudioSettings::default();
    }
    let Ok(bytes) = fs::read(path) else {
        return StudioSettings::default();
    };
    serde_json::from_slice(&bytes).unwrap_or_default()
}

/// Persist settings atomically to `path`, refusing symlinks at the target or parent directory.
pub fn save_settings(path: &Path, settings: &StudioSettings) -> Result<(), String> {
    if is_symlink(path) {
        return Err("Файл настроек не должен быть символической ссылкой".into());
    }
    let Some(parent) = path.parent() else {
        return Err("Некорректный путь к файлу настроек".into());
    };
    if is_symlink(parent) {
        return Err("Каталог настроек не должен быть символической ссылкой".into());
    }
    fs::create_dir_all(parent).map_err(|e| format!("create_dir_all: {e}"))?;
    let json = serde_json::to_vec_pretty(settings).map_err(|e| format!("serialize: {e}"))?;
    let tmp_path = parent.join(format!(".studio-settings.{}.tmp", std::process::id()));
    if is_symlink(&tmp_path) {
        return Err("Временный файл настроек не должен быть символической ссылкой".into());
    }
    fs::write(&tmp_path, json).map_err(|e| format!("write: {e}"))?;
    if let Err(e) = fs::rename(&tmp_path, path) {
        let _ = fs::remove_file(&tmp_path);
        return Err(format!("rename: {e}"));
    }
    Ok(())
}

pub fn load_default_settings() -> (StudioSettings, Option<PathBuf>) {
    let path = default_settings_path();
    let settings = path.as_deref().map(load_settings).unwrap_or_default();
    (settings, path)
}

pub fn save_default_settings(path: Option<&Path>, settings: &StudioSettings) -> Result<(), String> {
    let Some(p) = path else {
        return Err("Не удалось определить каталог конфигурации (HOME/XDG_CONFIG_HOME)".into());
    };
    save_settings(p, settings)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    fn test_dir(label: &str) -> PathBuf {
        let dir = std::env::current_dir()
            .unwrap()
            .join("target")
            .join(format!("settings-test-{label}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn round_trips_settings_and_handles_missing_or_corrupt_files() {
        let dir = test_dir("roundtrip");
        let path = dir.join("studio-settings.json");
        assert_eq!(load_settings(&path), StudioSettings::default());

        let light = StudioSettings {
            theme: ThemePreference::Light,
        };
        save_settings(&path, &light).unwrap();
        assert_eq!(load_settings(&path), light);

        fs::write(&path, b"{not json").unwrap();
        assert_eq!(load_settings(&path), StudioSettings::default());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn rejects_symlink_target_and_parent() {
        let dir = test_dir("symlink");
        let real = dir.join("real.json");
        let link = dir.join("link.json");
        fs::write(&real, b"{}").unwrap();
        symlink(&real, &link).unwrap();
        assert!(save_settings(&link, &StudioSettings::default()).is_err());

        let real_dir = dir.join("real-dir");
        let link_dir = dir.join("link-dir");
        fs::create_dir_all(&real_dir).unwrap();
        symlink(&real_dir, &link_dir).unwrap();
        assert!(save_settings(&link_dir.join("cfg.json"), &StudioSettings::default()).is_err());
        let _ = fs::remove_dir_all(&dir);
    }
}
