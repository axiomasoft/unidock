//! Safe local original-file staging and system opener (`xdg-open`) strictly inside local `tmp/`.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};

/// Reject system `/tmp` and `/var/tmp` paths so host originals never leak outside project `tmp/`.
pub fn is_forbidden_system_tmp(path: &Path) -> bool {
    let s = path.to_string_lossy();
    s == "/tmp" || s.starts_with("/tmp/") || s == "/var/tmp" || s.starts_with("/var/tmp/")
}

/// Resolve a safe local directory for downloaded originals (`--tmp-dir`, `UNIDOCK_TMP_DIR`,
/// scratch `TMPDIR` containing `/tmp/fs-`, or `<cwd>/tmp/studio-open`).
pub fn resolve_local_tmp_dir(explicit: Option<PathBuf>) -> Result<PathBuf, String> {
    if let Some(dir) = explicit {
        if is_forbidden_system_tmp(&dir) {
            return Err(format!(
                "Запрещён системный каталог временных файлов: {}",
                dir.display()
            ));
        }
        return ensure_private_dir(&dir);
    }
    if let Ok(raw) = std::env::var("UNIDOCK_TMP_DIR")
        && !raw.trim().is_empty()
    {
        let dir = PathBuf::from(raw.trim());
        if is_forbidden_system_tmp(&dir) {
            return Err(format!(
                "UNIDOCK_TMP_DIR указывает на системный /tmp: {}",
                dir.display()
            ));
        }
        return ensure_private_dir(&dir);
    }
    if let Ok(raw) = std::env::var("TMPDIR") {
        let dir = PathBuf::from(raw.trim());
        if raw.contains("/tmp/fs-") && !is_forbidden_system_tmp(&dir) {
            return ensure_private_dir(&dir.join("originals"));
        }
    }
    let cwd = std::env::current_dir().map_err(|e| format!("current_dir: {e}"))?;
    let base = if cwd.ends_with("apps/client") {
        cwd.parent()
            .and_then(Path::parent)
            .unwrap_or(&cwd)
            .to_path_buf()
    } else {
        cwd
    };
    let dir = base.join("tmp").join("studio-open");
    ensure_private_dir(&dir)
}

fn ensure_private_dir(path: &Path) -> Result<PathBuf, String> {
    let mut builder = fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    builder.mode(0o700);
    builder
        .create(path)
        .map_err(|e| format!("Не удалось создать {}: {e}", path.display()))?;
    Ok(path.to_path_buf())
}

/// Sanitize an untrusted filename into a single safe path component.
pub fn sanitize_filename(raw: &str, fallback: &str) -> String {
    let base = raw
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or("")
        .trim()
        .trim_matches('.');
    let cleaned: String = base
        .chars()
        .filter(|c| {
            !c.is_control() && !matches!(c, '/' | '\\' | ':' | '*' | '?' | '"' | '<' | '>' | '|')
        })
        .take(120)
        .collect();
    if cleaned.is_empty() {
        fallback.to_string()
    } else {
        cleaned
    }
}

/// Write original bytes with `0600` permissions inside `tmp_dir` and return the saved path.
pub fn stage_original_file(
    tmp_dir: &Path,
    filename: &str,
    bytes: &[u8],
) -> Result<PathBuf, String> {
    if is_forbidden_system_tmp(tmp_dir) {
        return Err(format!(
            "Отказ записи оригинала в системный /tmp: {}",
            tmp_dir.display()
        ));
    }
    ensure_private_dir(tmp_dir)?;
    let safe = sanitize_filename(filename, "original.bin");
    let target = tmp_dir.join(safe);
    let mut opts = OpenOptions::new();
    opts.write(true).create(true).truncate(true);
    #[cfg(unix)]
    opts.mode(0o600);
    let mut file = opts
        .open(&target)
        .map_err(|e| format!("Не удалось записать {}: {e}", target.display()))?;
    file.write_all(bytes)
        .map_err(|e| format!("Ошибка записи {}: {e}", target.display()))?;
    file.flush()
        .map_err(|e| format!("Ошибка сброса буфера {}: {e}", target.display()))?;
    Ok(target)
}

/// Open a staged file using the desktop viewer (`xdg-open` on Linux) without blocking the UI.
pub fn open_with_system_viewer(path: &Path) -> Result<(), String> {
    Command::new("xdg-open")
        .arg(path)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("Не удалось запустить xdg-open: {e}"))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_system_tmp_and_sanitizes_filenames() {
        assert!(is_forbidden_system_tmp(Path::new("/tmp")));
        assert!(is_forbidden_system_tmp(Path::new("/tmp/foo")));
        assert!(is_forbidden_system_tmp(Path::new("/var/tmp/bar")));
        assert!(!is_forbidden_system_tmp(Path::new(
            "/home/user/project/tmp/fs-abc/originals"
        )));
        assert!(resolve_local_tmp_dir(Some(PathBuf::from("/tmp/bad"))).is_err());
        assert_eq!(
            sanitize_filename("../../evil:file?.pdf", "doc.bin"),
            "evilfile.pdf"
        );
        assert_eq!(sanitize_filename("...", "fallback.bin"), "fallback.bin");
    }

    #[test]
    fn stages_original_inside_local_tmp() {
        let cwd = std::env::current_dir().unwrap();
        let dir = cwd
            .join("target")
            .join(format!("test-orig-{}", std::process::id()));
        let saved = stage_original_file(&dir, "sub/doc.pdf", b"%PDF-1.7").unwrap();
        assert!(saved.starts_with(&dir));
        assert_eq!(fs::read(&saved).unwrap(), b"%PDF-1.7");
        let _ = fs::remove_dir_all(&dir);
    }
}
