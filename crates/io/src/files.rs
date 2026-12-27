use anyhow::{Context, Result, ensure};
use std::{
    fs::{File, OpenOptions},
    io::{Read, Write},
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
};
use unidock_core::OriginalStore;
use unidock_model::*;
pub fn record(path: &Path, data: &[u8]) -> Result<()> {
    let parent = path.parent().context(Error::BadSchema)?;
    let mut f = OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(path)?;
    let res = (|| -> Result<()> {
        f.write_all(data)?;
        f.sync_all()?;
        Ok(())
    })();
    drop(f);
    if let Err(e) = res {
        let _ = std::fs::remove_file(path);
        return Err(e);
    }
    File::open(parent)?.sync_all()?;
    Ok(())
}
#[derive(Clone)]
pub struct Files {
    pub root: PathBuf,
    pub counter: Option<PathBuf>,
    pub reads: Arc<AtomicUsize>,
}
impl OriginalStore for Files {
    fn discard_staged(&self, token: &str) -> Result<()> {
        ensure!(id(token), Error::Denied);
        let p = self.root.join(token);
        if p.try_exists()? {
            std::fs::remove_file(p)?;
            File::open(&self.root)?.sync_all()?;
        }
        Ok(())
    }
    fn stage(&self, token: &str, r: &mut dyn Read, c: &HostCommand) -> Result<Vec<u8>> {
        self.stage_bounded(token, r, c, MAX_ORIGINAL)
    }
    fn open(&self, token: &str, c: &HostCommand) -> Result<Vec<u8>> {
        self.open_bounded(token, c, MAX_ORIGINAL)
    }
}
impl Files {
    pub fn stage_bounded(
        &self,
        token: &str,
        r: &mut dyn Read,
        c: &HostCommand,
        limit: u64,
    ) -> Result<Vec<u8>> {
        ensure!(c.bytes <= limit.min(MAX_ORIGINAL), Error::Limit);
        ensure!(id(token), Error::Denied);
        let p = self.root.join(token);
        let mut f = OpenOptions::new()
            .create_new(true)
            .write(true)
            .mode(0o400)
            .open(&p)?;
        let write_res = (|| -> Result<()> {
            let mut buf = vec![0; 65536];
            let mut len = 0;
            loop {
                let n = r.read(&mut buf)?;
                if n == 0 {
                    break;
                }
                len += n as u64;
                ensure!(len <= c.bytes, Error::Corrupt);
                f.write_all(&buf[..n])?;
            }
            ensure!(len == c.bytes, Error::Corrupt);
            f.sync_all()?;
            Ok(())
        })();
        drop(f);
        if let Err(e) = write_res {
            let _ = std::fs::remove_file(&p);
            return Err(e);
        }
        File::open(&self.root)?.sync_all()?;
        match self.open_bounded(token, c, limit) {
            Ok(buf) => Ok(buf),
            Err(e) => {
                let _ = std::fs::remove_file(&p);
                let _ = File::open(&self.root).and_then(|d| d.sync_all());
                Err(e)
            }
        }
    }
    pub fn open_bounded(&self, token: &str, c: &HostCommand, limit: u64) -> Result<Vec<u8>> {
        ensure!(c.bytes <= limit.min(MAX_ORIGINAL), Error::Limit);
        ensure!(id(token), Error::Denied);
        if let Some(path) = &self.counter {
            let mut f = OpenOptions::new().append(true).open(path)?;
            f.write_all(b"1")?;
            f.sync_data()?;
        }
        self.reads.fetch_add(1, Ordering::SeqCst);
        let mut buf = vec![];
        File::options()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(self.root.join(token))?
            .take(c.bytes + 1)
            .read_to_end(&mut buf)?;
        ensure!(
            buf.len() as u64 == c.bytes && hash(&buf) == c.sha,
            Error::Corrupt
        );
        Ok(buf)
    }
}
