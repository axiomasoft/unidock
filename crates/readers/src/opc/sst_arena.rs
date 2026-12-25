//! Disk-backed Shared Strings Table (SST) arena for E01 (>16 MiB workbooks).
//!
//! Keeps only `(offset: u64, len: u32)` slots in RAM when backed by a file, avoiding
//! full in-memory duplication of huge XLSX sharedStrings.xml tables.
use anyhow::{Result, ensure};
use fasynthes_model::Error;
use std::{
    fs::File,
    io::{Read, Seek, SeekFrom, Write},
};

enum Backing {
    Memory(Vec<u8>),
    Disk(File),
}

pub struct SstArena {
    backing: Backing,
    offsets: Vec<(u64, u32)>,
    written: u64,
    max_bytes: u64,
}

impl SstArena {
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

    pub fn get(&mut self, idx: usize) -> Result<String> {
        let &(offset, len) = self
            .offsets
            .get(idx)
            .ok_or_else(|| anyhow::anyhow!(Error::MissingString))?;
        let len_usize = len as usize;
        match &mut self.backing {
            Backing::Memory(buf) => {
                let start = offset as usize;
                let end = start + len_usize;
                Ok(std::str::from_utf8(&buf[start..end])?.to_owned())
            }
            Backing::Disk(file) => {
                file.seek(SeekFrom::Start(offset))?;
                let mut raw = vec![0u8; len_usize];
                file.read_exact(&mut raw)?;
                Ok(String::from_utf8(raw)?)
            }
        }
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
        matches!(self.backing, Backing::Disk(_))
    }

    pub fn ram_index_bytes(&self) -> usize {
        self.offsets.len() * std::mem::size_of::<(u64, u32)>()
    }
}
