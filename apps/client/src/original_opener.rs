//! Safe local original-file staging and system opener (`xdg-open`) strictly inside local `tmp/`.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};

#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};

static STAGE_SEQ: AtomicU64 = AtomicU64::new(0);

/// Strict allowlist of non-executable document/image extensions permitted for desktop opening.
pub const ALLOWED_DOCUMENT_EXTENSIONS: &[&str] = &[
    "pdf", "xlsx", "xlsm", "xlsb", "xls", "ods", "docx", "doc", "rtf", "txt", "csv", "png", "jpg",
    "jpeg", "tif", "tiff", "webp", "bmp", "xml", "gsfx",
];

#[cfg(all(
    target_os = "linux",
    any(
        target_arch = "aarch64",
        target_arch = "arm",
        target_arch = "powerpc",
        target_arch = "powerpc64"
    )
))]
const O_NOFOLLOW: i32 = 0o100000;
#[cfg(all(
    target_os = "linux",
    not(any(
        target_arch = "aarch64",
        target_arch = "arm",
        target_arch = "powerpc",
        target_arch = "powerpc64"
    ))
))]
const O_NOFOLLOW: i32 = 0o400000;
#[cfg(not(target_os = "linux"))]
const O_NOFOLLOW: i32 = 0x0100;

fn normalize_lexical(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for comp in path.components() {
        match comp {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

fn is_raw_system_tmp(norm: &Path) -> bool {
    norm == Path::new("/tmp")
        || norm.starts_with(Path::new("/tmp"))
        || norm == Path::new("/var/tmp")
        || norm.starts_with(Path::new("/var/tmp"))
}

/// Reject system `/tmp` and `/var/tmp` paths (including `//tmp`, `..` traversals, and symlinks).
pub fn is_forbidden_system_tmp(path: &Path) -> bool {
    let norm = normalize_lexical(path);
    if is_raw_system_tmp(&norm) {
        return true;
    }
    let mut probe = Some(path);
    while let Some(cur) = probe {
        if cur.exists() {
            if let Ok(canon) = fs::canonicalize(cur)
                && is_raw_system_tmp(&canon)
            {
                return true;
            }
            break;
        }
        probe = cur.parent();
    }
    false
}

/// Returns `true` only if `filename` has an extension on `ALLOWED_DOCUMENT_EXTENSIONS`.
pub fn is_allowed_document_extension(filename: &str) -> bool {
    let Some(ext) = Path::new(filename).extension().and_then(|e| e.to_str()) else {
        return false;
    };
    let lower = ext.to_ascii_lowercase();
    ALLOWED_DOCUMENT_EXTENSIONS.contains(&lower.as_str())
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
    if is_forbidden_system_tmp(path) {
        return Err(format!(
            "Запрещён системный каталог временных файлов: {}",
            path.display()
        ));
    }
    let mut builder = fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    builder.mode(0o700);
    builder
        .create(path)
        .map_err(|e| format!("Не удалось создать {}: {e}", path.display()))?;
    let canon = fs::canonicalize(path)
        .map_err(|e| format!("Не удалось канонизировать {}: {e}", path.display()))?;
    if is_raw_system_tmp(&canon) {
        return Err(format!(
            "Канонический каталог указывает на системный /tmp: {}",
            canon.display()
        ));
    }
    Ok(canon)
}

/// Sanitize an untrusted filename into a single safe path component (no leading `-` or `.`).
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
    let stripped = cleaned.trim_start_matches(['-', '.']).trim_end_matches('.');
    if stripped.is_empty() {
        fallback.to_string()
    } else {
        stripped.to_string()
    }
}

/// Write original bytes with `0600` permissions, `O_NOFOLLOW`, and `create_new(true)` inside
/// canonicalized `tmp_dir`, enforcing the strict document extension allowlist.
pub fn stage_original_file(
    tmp_dir: &Path,
    filename: &str,
    bytes: &[u8],
) -> Result<PathBuf, String> {
    let canonical_tmp_dir = ensure_private_dir(tmp_dir)?;
    let safe = sanitize_filename(filename, "");
    if safe.is_empty() || !is_allowed_document_extension(&safe) {
        return Err(format!(
            "Отказ открытия файла с неразрешённым расширением: {filename}"
        ));
    }
    let seq = STAGE_SEQ.fetch_add(1, Ordering::Relaxed);
    let unique = format!("{}-{seq}-{safe}", std::process::id());
    let target = canonical_tmp_dir.join(&unique);
    if target.parent() != Some(canonical_tmp_dir.as_path())
        || !target.starts_with(&canonical_tmp_dir)
    {
        return Err("Путь назначения выходит за пределы локального tmp/".into());
    }
    let mut opts = OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    opts.mode(0o600).custom_flags(O_NOFOLLOW);
    let mut file = opts
        .open(&target)
        .map_err(|e| format!("Не удалось записать {}: {e}", target.display()))?;
    if let Err(e) = file.write_all(bytes).and_then(|()| file.flush()) {
        drop(file);
        let _ = fs::remove_file(&target);
        return Err(format!("Ошибка записи {}: {e}", target.display()));
    }
    Ok(target)
}

/// Open a staged file using the desktop viewer (`xdg-open -- <path>` on Linux) without blocking
/// the UI, reaping the child process on a detached helper thread to avoid zombies.
pub fn open_with_system_viewer(path: &Path) -> Result<(), String> {
    let fname = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
    if !is_allowed_document_extension(fname) {
        return Err(format!(
            "Отказ запуска просмотра для неразрешённого расширения: {}",
            path.display()
        ));
    }
    let mut child = Command::new("xdg-open")
        .arg("--")
        .arg(path)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("Не удалось запустить xdg-open: {e}"))?;
    std::thread::spawn(move || {
        let _ = child.wait();
    });
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_system_tmp_variants_symlinks_and_sanitizes_filenames() {
        for bad in [
            "/tmp",
            "//tmp",
            "/tmp/foo",
            "/var/tmp/bar",
            "/home/../tmp/evil",
            "/var/./tmp/evil",
        ] {
            assert!(
                is_forbidden_system_tmp(Path::new(bad)),
                "expected bad: {bad}"
            );
        }
        assert!(!is_forbidden_system_tmp(Path::new(
            "/home/user/project/tmp/fs-abc/originals"
        )));
        assert!(resolve_local_tmp_dir(Some(PathBuf::from("/tmp/bad"))).is_err());
        assert_eq!(
            sanitize_filename("../../evil:file?.pdf", "doc.pdf"),
            "evilfile.pdf"
        );
        assert_eq!(sanitize_filename("--flag.pdf", "doc.pdf"), "flag.pdf");
        assert_eq!(sanitize_filename("...", "fallback.pdf"), "fallback.pdf");
    }

    #[test]
    fn enforces_document_extension_allowlist_and_unique_staging() {
        let cwd = std::env::current_dir().unwrap();
        let dir = cwd
            .join("target")
            .join(format!("test-orig-{}", std::process::id()));
        for blocked in [
            "evil.desktop",
            "run.sh",
            "xss.html",
            "pic.svg",
            "app.AppImage",
            "noext",
            "payload.bin",
        ] {
            assert!(
                stage_original_file(&dir, blocked, b"data").is_err(),
                "must block extension: {blocked}"
            );
        }
        let saved1 = stage_original_file(&dir, "sub/-doc.pdf", b"%PDF-1.7").unwrap();
        let saved2 = stage_original_file(&dir, "sub/-doc.pdf", b"%PDF-1.7").unwrap();
        let canon = fs::canonicalize(&dir).unwrap();
        assert!(saved1.starts_with(&canon));
        assert_ne!(saved1, saved2);
        assert_eq!(fs::read(&saved1).unwrap(), b"%PDF-1.7");
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(unix)]
    #[test]
    fn rejects_symlink_pointing_to_system_tmp() {
        let cwd = std::env::current_dir().unwrap();
        let base = cwd
            .join("target")
            .join(format!("test-orig-sym-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        fs::create_dir_all(&base).unwrap();
        let link = base.join("escape");
        std::os::unix::fs::symlink("/tmp", &link).unwrap();
        assert!(is_forbidden_system_tmp(&link));
        assert!(stage_original_file(&link, "doc.pdf", b"%PDF-1.7").is_err());
        let _ = fs::remove_dir_all(&base);
    }
}
