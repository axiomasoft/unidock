//! Safe local original-file staging and system opener (`xdg-open`) strictly inside local `tmp/`.

use std::collections::HashMap;
use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};

static STAGE_SEQ: AtomicU64 = AtomicU64::new(0);
static VIEWER_CACHE: OnceLock<Mutex<HashMap<String, String>>> = OnceLock::new();

/// Strict allowlist of non-executable document/image extensions permitted for desktop opening.
pub const ALLOWED_DOCUMENT_EXTENSIONS: &[&str] = &[
    "pdf", "xlsx", "xlsm", "xlsb", "xls", "ods", "docx", "doc", "rtf", "txt", "csv", "png", "jpg",
    "jpeg", "tif", "tiff", "webp", "bmp", "xml", "gge", "mge", "gsfx",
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

fn mime_for_extension(ext_lower: &str) -> Option<&'static str> {
    match ext_lower {
        "pdf" => Some("application/pdf"),
        "xlsx" | "xlsm" | "xlsb" => {
            Some("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        }
        "xls" => Some("application/vnd.ms-excel"),
        "ods" => Some("application/vnd.oasis.opendocument.spreadsheet"),
        "docx" => Some("application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        "doc" => Some("application/msword"),
        "rtf" => Some("application/rtf"),
        "txt" | "csv" => Some("text/plain"),
        _ => None,
    }
}

fn friendly_desktop_label(desktop_id: &str, ext_lower: &str) -> String {
    let id = desktop_id.trim();
    match id {
        "libreoffice-calc.desktop" => "LibreOffice Calc".into(),
        "libreoffice-writer.desktop" => "LibreOffice Writer".into(),
        "org.gnome.Evince.desktop" | "evince.desktop" => "Evince".into(),
        _ if id.starts_with("okularApplication_") => "Okular".into(),
        _ if matches!(ext_lower, "xlsx" | "xlsm" | "xlsb" | "xls" | "ods") => {
            if id.to_ascii_lowercase().contains("calc") {
                "LibreOffice Calc".into()
            } else {
                "системной программе".into()
            }
        }
        _ if !id.is_empty() => id.trim_end_matches(".desktop").replace(['-', '_'], " "),
        _ => "системной программе".into(),
    }
}

/// Resolve and cache a friendly desktop application name for opening `ext` via `xdg-open`.
pub fn preferred_viewer_label(ext: &str) -> String {
    let lower = ext.trim().trim_start_matches('.').to_ascii_lowercase();
    let Some(mime) = mime_for_extension(&lower) else {
        return "системной программе".into();
    };
    let cache = VIEWER_CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Ok(guard) = cache.lock()
        && let Some(cached) = guard.get(mime)
    {
        return cached.clone();
    }
    let desktop = Command::new("xdg-mime")
        .args(["query", "default", mime])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .ok()
        .filter(|o| o.status.success())
        .and_then(|o| String::from_utf8(o.stdout).ok())
        .unwrap_or_default();
    let label = friendly_desktop_label(&desktop, &lower);
    if let Ok(mut guard) = cache.lock() {
        guard.insert(mime.to_string(), label.clone());
    }
    label
}

/// Open a staged file using the desktop viewer (`xdg-open <path>` on Linux) without blocking
/// the UI on long-lived viewers, while reporting fast launch failures and reaping the child.
pub fn open_with_system_viewer(path: &Path) -> Result<(), String> {
    let fname = path.file_name().and_then(|n| n.to_str()).unwrap_or("");
    if !is_allowed_document_extension(fname) {
        return Err(format!(
            "Отказ запуска просмотра для неразрешённого расширения: {}",
            path.display()
        ));
    }
    let canon = fs::canonicalize(path)
        .map_err(|e| format!("Файл оригинала недоступен {}: {e}", path.display()))?;
    let canon_name = canon.file_name().and_then(|n| n.to_str()).unwrap_or("");
    if !canon.is_file() || !is_allowed_document_extension(canon_name) {
        return Err(format!("Недопустимый файл оригинала: {}", canon.display()));
    }
    if is_forbidden_system_tmp(&canon) {
        return Err(format!(
            "Запрещён системный каталог временных файлов: {}",
            canon.display()
        ));
    }
    if !canon.is_absolute() || canon.as_os_str().to_string_lossy().starts_with('-') {
        return Err(format!(
            "Небезопасный путь для открытия: {}",
            canon.display()
        ));
    }
    spawn_desktop_opener("xdg-open", &canon)
}

fn read_bounded_stderr(pipe: Option<std::process::ChildStderr>) -> String {
    let Some(pipe) = pipe else {
        return String::new();
    };
    let mut buf = Vec::new();
    let _ = pipe.take(2048).read_to_end(&mut buf);
    String::from_utf8_lossy(&buf).trim().to_string()
}

fn spawn_desktop_opener(program: &str, target: &Path) -> Result<(), String> {
    let mut child = Command::new(program)
        .arg(target)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("Не удалось запустить {program}: {e}"))?;
    let stderr = child.stderr.take();
    let deadline = Instant::now() + Duration::from_millis(800);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                if status.success() {
                    return Ok(());
                }
                let detail = read_bounded_stderr(stderr);
                return if detail.is_empty() {
                    Err(format!("{program} завершился с ошибкой ({status})"))
                } else {
                    Err(format!(
                        "{program} завершился с ошибкой ({status}): {detail}"
                    ))
                };
            }
            Ok(None) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(25));
            }
            Ok(None) => {
                std::thread::spawn(move || {
                    if let Some(mut pipe) = stderr {
                        let _ = io::copy(&mut pipe, &mut io::sink());
                    }
                    let _ = child.wait();
                });
                return Ok(());
            }
            Err(e) => {
                return Err(format!("Ошибка ожидания {program}: {e}"));
            }
        }
    }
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

    #[test]
    fn maps_viewer_desktop_ids_to_friendly_labels() {
        assert_eq!(
            friendly_desktop_label("libreoffice-calc.desktop\n", "xlsx"),
            "LibreOffice Calc"
        );
        assert_eq!(
            friendly_desktop_label("libreoffice-calc.desktop", "xls"),
            "LibreOffice Calc"
        );
        assert_eq!(
            friendly_desktop_label("libreoffice-writer.desktop", "docx"),
            "LibreOffice Writer"
        );
        assert_eq!(
            friendly_desktop_label("org.gnome.Evince.desktop", "pdf"),
            "Evince"
        );
        assert_eq!(
            friendly_desktop_label("okularApplication_pdf.desktop", "pdf"),
            "Okular"
        );
        assert_eq!(friendly_desktop_label("", "bin"), "системной программе");
        assert_eq!(preferred_viewer_label("bin"), "системной программе");
    }

    #[test]
    fn desktop_opener_validates_paths_and_reports_exit_status() {
        assert!(open_with_system_viewer(Path::new("/tmp/fake.pdf")).is_err());
        assert!(open_with_system_viewer(Path::new("relative-missing.pdf")).is_err());
        assert!(open_with_system_viewer(Path::new("bad.sh")).is_err());
        assert!(spawn_desktop_opener("/bin/true", Path::new("/nonexistent")).is_ok());
        assert!(spawn_desktop_opener("/bin/false", Path::new("/nonexistent")).is_err());
        let err = spawn_desktop_opener("xdg-open", Path::new("--invalid-option-test")).unwrap_err();
        assert!(err.contains("xdg-open"), "unexpected error: {err}");
        assert!(
            !err.contains("unexpected option '--'"),
            "must not pass '--' to xdg-open: {err}"
        );
    }
}
