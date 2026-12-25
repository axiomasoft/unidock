//! Disk-backed Shared Strings Table (SST) arena for E01 (>16 MiB workbooks).
//!
//! Refactored around `SstArenaCore<B: BackingBytes>` and `AlignedHeapBuf` so the
//! arena logic can be verified under Miri (Tree Borrows) and Kani without relying
//! on OS `mmap` syscalls, while `SstArena<'a>` keeps zero-syscall operation inside seccomp.
use anyhow::{Result, ensure};
use std::{
    borrow::Cow,
    fs::File,
    io::{ErrorKind, Seek, SeekFrom, Write},
    os::unix::fs::FileExt,
};
use unidock_model::{EXPANDED, Error};

/// Abstract byte backing storage for `SstArenaCore`.
pub trait BackingBytes {
    fn write_at(&mut self, offset: u64, bytes: &[u8]) -> Result<()>;
    fn read_cow(&self, offset: u64, len: usize) -> Result<Cow<'_, str>>;
    fn is_disk_backed(&self) -> bool;
    fn is_mapped(&self) -> bool;
}

/// Heap-allocated byte buffer suitable for Miri (Tree Borrows) and Kani checks.
#[derive(Default)]
pub struct AlignedHeapBuf(Vec<u8>);

impl AlignedHeapBuf {
    pub fn new() -> Self {
        Self(Vec::new())
    }
}

impl BackingBytes for AlignedHeapBuf {
    fn write_at(&mut self, offset: u64, bytes: &[u8]) -> Result<()> {
        let start = usize::try_from(offset).map_err(|_| anyhow::anyhow!(Error::Limit))?;
        ensure!(start == self.0.len(), Error::Corrupt);
        self.0
            .try_reserve(bytes.len())
            .map_err(|_| anyhow::anyhow!(Error::Limit))?;
        self.0.extend_from_slice(bytes);
        Ok(())
    }

    fn read_cow(&self, offset: u64, len: usize) -> Result<Cow<'_, str>> {
        let start = usize::try_from(offset).map_err(|_| anyhow::anyhow!(Error::MissingString))?;
        let end = start
            .checked_add(len)
            .ok_or_else(|| anyhow::anyhow!(Error::Limit))?;
        let slice = self
            .0
            .get(start..end)
            .ok_or_else(|| anyhow::anyhow!(Error::MissingString))?;
        Ok(Cow::Borrowed(std::str::from_utf8(slice)?))
    }

    fn is_disk_backed(&self) -> bool {
        false
    }

    fn is_mapped(&self) -> bool {
        false
    }
}

/// Generic SST arena storing only `(offset: u64, len: u32)` slots in RAM.
pub struct SstArenaCore<B: BackingBytes> {
    backing: B,
    offsets: Vec<(u64, u32)>,
    written: u64,
    max_bytes: u64,
}

impl<B: BackingBytes> SstArenaCore<B> {
    pub fn new(backing: B, max_bytes: u64) -> Self {
        Self {
            backing,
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
        self.offsets
            .try_reserve(1)
            .map_err(|_| anyhow::anyhow!(Error::Limit))?;
        let start = self.written;
        self.backing.write_at(start, bytes)?;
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
        self.backing.read_cow(offset, len as usize)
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
        self.backing.is_disk_backed()
    }

    pub fn is_mapped(&self) -> bool {
        self.backing.is_mapped()
    }

    pub fn ram_index_bytes(&self) -> usize {
        self.offsets.len() * std::mem::size_of::<(u64, u32)>()
    }
}

pub enum Backing<'a> {
    Memory(AlignedHeapBuf),
    Mapped(&'a mut [u8]),
    Disk(File),
}

impl BackingBytes for Backing<'_> {
    fn write_at(&mut self, offset: u64, bytes: &[u8]) -> Result<()> {
        match self {
            Backing::Memory(buf) => buf.write_at(offset, bytes),
            Backing::Mapped(buf) => {
                let s = usize::try_from(offset).map_err(|_| anyhow::anyhow!(Error::Limit))?;
                let e = s
                    .checked_add(bytes.len())
                    .ok_or_else(|| anyhow::anyhow!(Error::Limit))?;
                buf.get_mut(s..e)
                    .ok_or_else(|| anyhow::anyhow!(Error::Limit))?
                    .copy_from_slice(bytes);
                Ok(())
            }
            Backing::Disk(file) => {
                file.seek(SeekFrom::End(0))?;
                file.write_all(bytes)?;
                Ok(())
            }
        }
    }

    fn read_cow(&self, offset: u64, len: usize) -> Result<Cow<'_, str>> {
        match self {
            Backing::Memory(buf) => buf.read_cow(offset, len),
            Backing::Mapped(buf) => {
                let start =
                    usize::try_from(offset).map_err(|_| anyhow::anyhow!(Error::MissingString))?;
                let end = start
                    .checked_add(len)
                    .ok_or_else(|| anyhow::anyhow!(Error::Limit))?;
                let slice = buf
                    .get(start..end)
                    .ok_or_else(|| anyhow::anyhow!(Error::MissingString))?;
                Ok(Cow::Borrowed(std::str::from_utf8(slice)?))
            }
            Backing::Disk(file) => {
                let mut raw = Vec::new();
                raw.try_reserve_exact(len)
                    .map_err(|_| anyhow::anyhow!(Error::Limit))?;
                raw.resize(len, 0u8);
                let mut filled = 0usize;
                while filled < len {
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

    fn is_disk_backed(&self) -> bool {
        matches!(self, Backing::Disk(_) | Backing::Mapped(_))
    }

    fn is_mapped(&self) -> bool {
        matches!(self, Backing::Mapped(_))
    }
}

pub struct SstArena<'a>(SstArenaCore<Backing<'a>>);

impl Default for SstArena<'_> {
    fn default() -> Self {
        Self(SstArenaCore::new(
            Backing::Memory(AlignedHeapBuf::new()),
            EXPANDED,
        ))
    }
}

impl SstArena<'static> {
    pub fn in_memory(max_bytes: u64) -> Self {
        Self(SstArenaCore::new(
            Backing::Memory(AlignedHeapBuf::new()),
            max_bytes,
        ))
    }

    pub fn from_file(file: File, max_bytes: u64) -> Self {
        Self(SstArenaCore::new(Backing::Disk(file), max_bytes))
    }
}

impl<'a> SstArena<'a> {
    pub fn from_mapped(buf: &'a mut [u8]) -> Self {
        let max_bytes = buf.len() as u64;
        Self(SstArenaCore::new(Backing::Mapped(buf), max_bytes))
    }

    pub fn push(&mut self, value: &str) -> Result<usize> {
        self.0.push(value)
    }

    pub fn get_cow(&self, idx: usize) -> Result<Cow<'_, str>> {
        self.0.get_cow(idx)
    }

    pub fn get(&self, idx: usize) -> Result<String> {
        self.0.get(idx)
    }

    pub fn len(&self) -> usize {
        self.0.len()
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    pub fn stored_bytes(&self) -> u64 {
        self.0.stored_bytes()
    }

    pub fn is_disk_backed(&self) -> bool {
        self.0.is_disk_backed()
    }

    pub fn is_mapped(&self) -> bool {
        self.0.is_mapped()
    }

    pub fn ram_index_bytes(&self) -> usize {
        self.0.ram_index_bytes()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn arena_core_aligned_heap_roundtrip_and_limit() {
        let mut arena = SstArenaCore::new(AlignedHeapBuf::new(), 16);
        let i0 = arena.push("alpha").unwrap();
        let i1 = arena.push("beta").unwrap();
        assert_eq!(arena.get_cow(i0).unwrap().as_ref(), "alpha");
        assert_eq!(arena.get(i1).unwrap(), "beta");
        assert_eq!(arena.len(), 2);
        assert!(arena.push("0123456789").is_err());
        assert!(arena.get(99).is_err());
    }
}

#[cfg(kani)]
mod kani_proofs {
    use super::*;

    #[kani::proof]
    fn verify_sst_arena_core_bounds() {
        let mut arena = SstArenaCore::new(AlignedHeapBuf::new(), 32);
        let _ = arena.push("ok");
        let idx: usize = kani::any();
        let res = arena.get_cow(idx);
        if idx == 0 {
            assert!(res.is_ok());
        } else {
            assert!(res.is_err());
        }
    }
}
