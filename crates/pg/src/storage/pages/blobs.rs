//! Content-addressed `lib_blob` filesystem storage with `O_NOFOLLOW` and `/tmp` rejection.

use crate::*;
use std::io::{Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use unidock_model::Error;

pub const MAX_BLOB_READ_BYTES: u64 = 64 << 20;
static BLOB_TMP_SEQ: AtomicU64 = AtomicU64::new(0);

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

fn is_system_tmp_path(path: &Path) -> bool {
    let norm = normalize_lexical(path);
    norm == Path::new("/tmp")
        || norm.starts_with(Path::new("/tmp"))
        || norm == Path::new("/var/tmp")
        || norm.starts_with(Path::new("/var/tmp"))
}

fn reject_system_tmp(path: &Path) -> Result<()> {
    ensure!(!is_system_tmp_path(path), Error::Configuration);
    let mut probe = Some(path);
    while let Some(cur) = probe {
        if cur.exists() {
            let canon = std::fs::canonicalize(cur)?;
            ensure!(!is_system_tmp_path(&canon), Error::Configuration);
            break;
        }
        probe = cur.parent();
    }
    Ok(())
}

pub fn blob_volume_dir() -> Result<PathBuf> {
    let dir = if let Some(val) = std::env::var_os("UNIDOCK_BLOB_DIR") {
        PathBuf::from(val)
    } else if let Some(val) = std::env::var_os("UNIDOCK_TEST_TMP") {
        PathBuf::from(val).join("lib_blob")
    } else if let Some(val) = std::env::var_os("TMPDIR") {
        PathBuf::from(val).join("lib_blob")
    } else {
        anyhow::bail!(Error::Configuration);
    };
    reject_system_tmp(&dir)?;
    if !dir.exists() {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&dir)?;
    }
    let canon = std::fs::canonicalize(&dir)?;
    ensure!(!is_system_tmp_path(&canon), Error::Configuration);
    Ok(canon)
}

fn read_blob_from_dir(dir: &Path, blob_sha_hex: &str) -> Result<Vec<u8>> {
    use std::os::unix::fs::OpenOptionsExt;
    let path = dir.join(blob_sha_hex);
    let f = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(O_NOFOLLOW)
        .open(&path)?;
    let mut data = Vec::new();
    f.take(MAX_BLOB_READ_BYTES + 1).read_to_end(&mut data)?;
    ensure!(data.len() as u64 <= MAX_BLOB_READ_BYTES, Error::Limit);
    ensure!(hash(&data) == blob_sha_hex, Error::Corrupt);
    Ok(data)
}

pub fn write_blob_bytes(blob_sha_hex: &str, data: &[u8]) -> Result<()> {
    ensure!(
        blob_sha_hex.len() == 64 && blob_sha_hex.bytes().all(|b| b.is_ascii_hexdigit()),
        Error::BadSchema
    );
    ensure!(data.len() as u64 <= MAX_BLOB_READ_BYTES, Error::Limit);
    let dir = blob_volume_dir()?;
    let target = dir.join(blob_sha_hex);
    if target.exists() {
        let _ = read_blob_from_dir(&dir, blob_sha_hex)?;
        return Ok(());
    }
    let seq = BLOB_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = dir.join(format!(".tmp-{blob_sha_hex}-{}-{seq}", std::process::id()));
    let write_res = (|| -> Result<()> {
        use std::os::unix::fs::OpenOptionsExt;
        let mut f = std::fs::OpenOptions::new()
            .create_new(true)
            .write(true)
            .mode(0o600)
            .custom_flags(O_NOFOLLOW)
            .open(&tmp)?;
        f.write_all(data)?;
        f.sync_all()?;
        Ok(())
    })();
    if let Err(e) = write_res {
        let _ = std::fs::remove_file(&tmp);
        return Err(e);
    }
    if let Err(e) = std::fs::rename(&tmp, &target) {
        let _ = std::fs::remove_file(&tmp);
        return Err(e.into());
    }
    std::fs::File::open(&dir)?.sync_all()?;
    Ok(())
}

pub fn read_blob_bytes(blob_sha_hex: &str) -> Result<Vec<u8>> {
    ensure!(
        blob_sha_hex.len() == 64 && blob_sha_hex.bytes().all(|b| b.is_ascii_hexdigit()),
        Error::BadSchema
    );
    let dir = blob_volume_dir()?;
    read_blob_from_dir(&dir, blob_sha_hex)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_system_tmp_variants_and_symlink_blobs() {
        for bad in ["/tmp", "//tmp", "/tmp/sub", "/var/tmp/sub", "/a/../tmp/x"] {
            assert!(is_system_tmp_path(Path::new(bad)), "expected bad: {bad}");
        }
        assert!(!is_system_tmp_path(Path::new(
            "/home/user/project/tmp/lib_blob"
        )));

        let dir = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../target")
            .join(format!("test-blob-nofollow-{}", std::process::id()));
        let _ = std::fs::create_dir_all(&dir);
        let payload = b"blob-content";
        let sha_hex = hash(payload);
        let real_path = dir.join("real");
        let link_path = dir.join(&sha_hex);
        let _ = std::fs::remove_file(&link_path);
        std::fs::write(&real_path, payload).unwrap();
        std::os::unix::fs::symlink(&real_path, &link_path).unwrap();
        assert!(read_blob_from_dir(&dir, &sha_hex).is_err());
        let _ = std::fs::remove_dir_all(&dir);
    }
}
