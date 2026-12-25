//! Separate per-object DEK keystore for legal erasure without rewriting WORM backups.
use anyhow::{Result, ensure};
use std::{
    fs::{self, DirBuilder, File, OpenOptions},
    io::{ErrorKind, Read, Write},
    os::unix::fs::{DirBuilderExt, OpenOptionsExt},
    path::PathBuf,
};
use unidock_core::shredding::{Dek, ShredEnvelope, open, seal};
use unidock_model::{Error, id};

pub struct DekKeyStore {
    pub root: PathBuf,
}

impl DekKeyStore {
    pub fn new(root: PathBuf) -> Result<Self> {
        DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&root)?;
        Ok(Self { root })
    }

    fn key_path(&self, object_id: &str) -> Result<PathBuf> {
        ensure!(id(object_id), Error::BadSchema);
        Ok(self.root.join(format!("{object_id}.dek")))
    }

    fn tombstone_path(&self, object_id: &str) -> Result<PathBuf> {
        ensure!(id(object_id), Error::BadSchema);
        Ok(self.root.join(format!("{object_id}.shredded")))
    }

    fn sync_dir(&self) -> Result<()> {
        File::open(&self.root)?.sync_all()?;
        Ok(())
    }

    pub fn create_dek(&self, object_id: &str) -> Result<Dek> {
        ensure!(!self.tombstone_path(object_id)?.exists(), Error::Denied);
        let path = self.key_path(object_id)?;
        let mut raw = [0u8; 32];
        File::open("/dev/urandom")?.read_exact(&mut raw)?;
        let mut f = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)?;
        f.write_all(&raw)?;
        f.sync_all()?;
        drop(f);
        self.sync_dir()?;
        Ok(Dek(raw))
    }

    pub fn load_dek(&self, object_id: &str) -> Result<Dek> {
        let path = self.key_path(object_id)?;
        let mut f = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&path)
            .map_err(|_| anyhow::anyhow!(Error::Denied))?;
        let mut raw = [0u8; 32];
        f.read_exact(&mut raw)
            .map_err(|_| anyhow::anyhow!(Error::Corrupt))?;
        let dek = Dek(raw);
        ensure!(!dek.is_zeroized(), Error::Denied);
        Ok(dek)
    }

    /// Overwrites key material with zeros, fsyncs, unlinks, records a tombstone, and fsyncs the parent directory.
    pub fn shred_dek(&self, object_id: &str) -> Result<bool> {
        let path = self.key_path(object_id)?;
        let tomb = self.tombstone_path(object_id)?;
        if !path.exists() {
            return Ok(false);
        }
        let mut f = OpenOptions::new()
            .write(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&path)?;
        f.write_all(&[0u8; 32])?;
        f.sync_all()?;
        drop(f);
        fs::remove_file(&path)?;
        let tf = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(&tomb)?;
        tf.sync_all()?;
        drop(tf);
        self.sync_dir()?;
        Ok(true)
    }

    pub fn seal_object(&self, object_id: &str, plaintext: &[u8]) -> Result<ShredEnvelope> {
        ensure!(!self.tombstone_path(object_id)?.exists(), Error::Denied);
        let path = self.key_path(object_id)?;
        let dek = match OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&path)
        {
            Ok(mut f) => {
                let mut raw = [0u8; 32];
                f.read_exact(&mut raw)
                    .map_err(|_| anyhow::anyhow!(Error::Corrupt))?;
                let d = Dek(raw);
                ensure!(!d.is_zeroized(), Error::Denied);
                d
            }
            Err(e) if e.kind() == ErrorKind::NotFound => self.create_dek(object_id)?,
            Err(_) => anyhow::bail!(Error::Denied),
        };
        let mut nonce = [0u8; 16];
        File::open("/dev/urandom")?.read_exact(&mut nonce)?;
        Ok(seal(object_id, &dek, nonce, plaintext)?)
    }

    pub fn open_object(&self, envelope: &ShredEnvelope) -> Result<Vec<u8>> {
        let dek = self.load_dek(&envelope.object_id)?;
        Ok(open(envelope, &dek)?)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dek_keystore_roundtrip_and_irreversible_shred() {
        let dir = tempfile::tempdir().unwrap();
        let store = DekKeyStore::new(dir.path().to_path_buf()).unwrap();
        let data = b"sensitive worm backup payload";
        let env = store.seal_object("doc_152fz", data).unwrap();
        assert_eq!(store.open_object(&env).unwrap(), data);
        assert!(store.shred_dek("doc_152fz").unwrap());
        assert!(!store.shred_dek("doc_152fz").unwrap());
        assert_eq!(
            Error::from_anyhow(&store.open_object(&env).unwrap_err()),
            Some(Error::Denied)
        );
        assert_eq!(
            Error::from_anyhow(&store.seal_object("doc_152fz", data).unwrap_err()),
            Some(Error::Denied)
        );
    }
}
