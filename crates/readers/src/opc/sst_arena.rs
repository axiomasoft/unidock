//! Disk-backed Shared Strings Table (SST) arena for E01 (>16 MiB workbooks).
//!
//! Keeps only `(offset: u64, len: u32)` slots in RAM when backed by a file or
//! pre-allocated unlinked `MmapMut`, avoiding full in-memory duplication of huge
//! XLSX sharedStrings.xml tables and requiring zero syscalls inside seccomp.
use anyhow::{Result, ensure};
use std::{
    borrow::Cow,
    fs::File,
    io::{ErrorKind, Seek, SeekFrom, Write},
    os::unix::fs::FileExt,
};
use unidock_model::{EXPANDED, Error};

enum Backing<'a> {
    Memory(Vec<u8>),
    Mapped(&'a mut [u8]),
    Disk(File),
}

pub struct SstArena<'a> {
    backing: Backing<'a>,
    offsets: Vec<(u64, u32)>,
    written: u64,
    max_bytes: u64,
}

impl Default for SstArena<'_> {
    fn default() -> Self {
        Self {
            backing: Backing::Memory(Vec::new()),
            offsets: Vec::new(),
            written: 0,
            max_bytes: EXPANDED,
        }
    }
}

impl SstArena<'static> {
    pub fn in_memory(max_bytes: u64) -> Self {
        Self {
            backing: Backing::Memory(Vec::new()),
            offsets: Vec::new(),
            written: 0,
            max_bytes,
        }
    }

    pub fn from_file(file: File, max_bytes: u64) -> Self {
        Self {
            backing: Backing::Disk(file),
            offsets: Vec::new(),
            written: 0,
            max_bytes,
        }
    }
}

impl<'a> SstArena<'a> {
    pub fn from_mapped(buf: &'a mut [u8]) -> Self {
        let max_bytes = buf.len() as u64;
        Self {
            backing: Backing::Mapped(buf),
            offsets: Vec::new(),
            written: 0,
            max_bytes,
        }
    }

    pub fn push(&mut self, value: &str) -> Result<usize> {
        let bytes = value.as_bytes();
        let len_u32 = u32::try_from(bytes.len()).map_err(|_| anyhow::anyhow!(Error::Limit))?;
        let next = self
            .written
            .checked_add(bytes.len() as u64)
            .ok_or_else(|| anyhow::anyhow!(Error::Limit))?;
        ensure!(next <= self.max_bytes, Error::Limit);
        let start = self.written;
        match &mut self.backing {
            Backing::Memory(buf) => buf.extend_from_slice(bytes),
            Backing::Mapped(buf) => {
                let s = usize::try_from(start).map_err(|_| anyhow::anyhow!(Error::Limit))?;
                let e = usize::try_from(next).map_err(|_| anyhow::anyhow!(Error::Limit))?;
                buf.get_mut(s..e)
                    .ok_or_else(|| anyhow::anyhow!(Error::Limit))?
                    .copy_from_slice(bytes);
            }
            Backing::Disk(file) => {
                file.seek(SeekFrom::End(0))?;
                file.write_all(bytes)?;
            }
        }
        let idx = self.offsets.len();
        self.offsets.push((start, len_u32));
        self.written = next;
        Ok(idx)
    }

    pub fn get_cow(&self, idx: usize) -> Result<Cow<'_, str>> {
        let &(offset, len) = self
            .offsets
            .get(idx)
            .ok_or_else(|| anyhow::anyhow!(Error::MissingString))?;
        let len_usize = len as usize;
        match &self.backing {
            Backing::Memory(buf) => {
                let start = offset as usize;
                let end = start + len_usize;
                Ok(Cow::Borrowed(std::str::from_utf8(&buf[start..end])?))
            }
            Backing::Mapped(buf) => {
                let start = offset as usize;
                let end = start + len_usize;
                Ok(Cow::Borrowed(std::str::from_utf8(&buf[start..end])?))
            }
            Backing::Disk(file) => {
                let mut raw = vec![0u8; len_usize];
                let mut filled = 0usize;
                while filled < len_usize {
                    let n = file.read_at(&mut raw[filled..], offset + filled as u64)?;
                    ensure!(
                        n > 0,
                        std::io::Error::new(ErrorKind::UnexpectedEof, "truncated SST arena")
                    );
                    filled += n;
                }
                Ok(Cow::Owned(String::from_utf8(raw)?))
            }
        }
    }

    pub fn get(&self, idx: usize) -> Result<String> {
        self.get_cow(idx).map(Cow::into_owned)
    }

    pub fn len(&self) -> usize {
        self.offsets.len()
    }

    pub fn is_empty(&self) -> bool {
        self.offsets.is_empty()
    }

    pub fn stored_bytes(&self) -> u64 {
        self.written
    }

    pub fn is_disk_backed(&self) -> bool {
        matches!(self.backing, Backing::Disk(_) | Backing::Mapped(_))
    }

    pub fn is_mapped(&self) -> bool {
        matches!(self.backing, Backing::Mapped(_))
    }

    pub fn ram_index_bytes(&self) -> usize {
        self.offsets.len() * std::mem::size_of::<(u64, u32)>()
    }
}
