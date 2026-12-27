use anyhow::{Result, bail, ensure};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    ffi::{CStr, c_char, c_void},
    io::Cursor,
    ptr,
};
use unidock_model::{Error, hash};

type Handle = *mut c_void;
#[link(name = "libarchive.so.13", kind = "dylib", modifiers = "+verbatim")]
unsafe extern "C" {
    fn archive_read_new() -> Handle;
    fn archive_read_support_format_zip_streamable(a: Handle) -> i32;
    fn archive_read_open_memory(a: Handle, b: *const u8, n: usize) -> i32;
    fn archive_read_next_header(a: Handle, e: *mut Handle) -> i32;
    fn archive_read_header_position(a: Handle) -> i64;
    fn archive_entry_pathname(e: Handle) -> *const c_char;
    fn archive_read_data(a: Handle, b: *mut u8, n: usize) -> isize;
    fn archive_read_free(a: Handle) -> i32;
}
struct Archive(Handle);
impl Drop for Archive {
    fn drop(&mut self) {
        unsafe {
            archive_read_free(self.0);
        }
    }
}
pub struct Package<'a> {
    pub files: BTreeMap<String, &'a [u8]>,
    pub inventory: Vec<Value>,
}
impl Package<'_> {
    pub fn get(&self, key: &str) -> Result<&[u8]> {
        self.files
            .get(key)
            .copied()
            .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))
    }
}
pub fn unpack<'a>(input: &[u8], mut scratch: &'a mut [u8]) -> Result<Package<'a>> {
    if input.starts_with(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") {
        let marker: Vec<_> = "EncryptedPackage"
            .encode_utf16()
            .flat_map(u16::to_le_bytes)
            .collect();
        if input.windows(marker.len()).any(|x| x == marker) {
            bail!(Error::Encrypted)
        }
    }
    if input.starts_with(b"PK\x07\x08") {
        bail!(Error::Multivolume);
    }
    ensure!(input.starts_with(b"PK\x03\x04"), Error::Unsupported);
    // Reject spanned/multi-disk ZIP archives before handing bytes to libarchive.
    let tail_start = input.len().saturating_sub(65_557);
    if let Some(rel) = input[tail_start..]
        .windows(4)
        .rposition(|w| w == b"PK\x05\x06")
    {
        let eocd = &input[tail_start + rel..];
        if eocd.len() >= 22 {
            let disk_no = u16::from_le_bytes([eocd[4], eocd[5]]);
            let cd_disk = u16::from_le_bytes([eocd[6], eocd[7]]);
            if disk_no != 0 || cd_disk != 0 {
                bail!(Error::Multivolume);
            }
        }
    }
    let zip = zip::ZipArchive::new(Cursor::new(input))?;
    ensure!(zip.len() <= 256, Error::Limit);
    ensure!(!zip.has_duplicate_names(), Error::Ambiguous);
    let mut dir = Vec::new();
    dir.try_reserve(zip.len())
        .map_err(|_| anyhow::anyhow!(Error::Limit))?;
    for i in 0..zip.len() {
        let f = zip.by_index_data(i)?;
        ensure!(!f.encrypted(), Error::Encrypted);
        dir.push((
            f.header_start(),
            f.name_raw().to_vec(),
            f.size(),
            f.crc32(),
            i,
            f.compressed_size(),
            format!("{:?}", f.compression()),
        ));
    }
    dir.sort();
    // In the sandbox's C locale libarchive cannot convert UTF-8 entry names and
    // invokes glibc iconv_open -> openat(gconv-modules.cache) even on pure-ASCII
    // names when bit 11 (0x0800) is set, which violates SECCOMP_RET_KILL_PROCESS.
    // Clear bit 11 on a private copy for every flagged entry whose local header
    // matches the central directory (and is valid UTF-8 if non-ASCII). Original
    // flags are preserved in inventory from the unmodified `input`.
    let mut stream = std::borrow::Cow::Borrowed(input);
    let mut had_non_ascii_utf8 = false;
    for (offset, name, ..) in &dir {
        let start = usize::try_from(*offset)?;
        let header = input
            .get(start..)
            .and_then(|b| b.get(..30 + name.len()))
            .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
        if !name.is_ascii() {
            ensure!(
                header.starts_with(b"PK\x03\x04")
                    && header[7] & 8 != 0
                    && u16::from_le_bytes([header[26], header[27]]) as usize == name.len()
                    && header[30..] == **name
                    && std::str::from_utf8(name).is_ok(),
                Error::Ambiguous
            );
            had_non_ascii_utf8 = true;
            stream.to_mut()[start + 7] &= !8;
        } else if header.starts_with(b"PK\x03\x04") && (header[7] & 8) != 0 {
            ensure!(
                u16::from_le_bytes([header[26], header[27]]) as usize == name.len()
                    && header[30..] == **name,
                Error::Ambiguous
            );
            stream.to_mut()[start + 7] &= !8;
        }
    }
    let mut names = std::collections::BTreeSet::new();
    let mut files = BTreeMap::new();
    let mut inventory = vec![];
    let mut remaining = scratch.len() as u64;
    // libarchive borrows input until the handle is freed. Header strings live only until next_header.
    unsafe {
        let a = Archive(archive_read_new());
        ensure!(
            !a.0.is_null()
                && archive_read_support_format_zip_streamable(a.0) == 0
                && archive_read_open_memory(a.0, stream.as_ptr(), stream.len()) == 0,
            Error::Ambiguous
        );
        let mut e = ptr::null_mut();
        for (offset, name, len, crc, i, packed, method) in dir {
            ensure!(len <= remaining, Error::Limit);
            remaining -= len;
            ensure!(
                archive_read_next_header(a.0, &mut e) == 0 && !e.is_null(),
                Error::Ambiguous
            );
            let path = archive_entry_pathname(e);
            ensure!(
                !path.is_null()
                    && CStr::from_ptr(path).to_bytes() == name
                    && archive_read_header_position(a.0) == offset as i64,
                Error::Ambiguous
            );
            let name = String::from_utf8(name)?;
            ensure!(
                names.insert(name.to_lowercase())
                    && !name.chars().any(char::is_control)
                    && (name.is_ascii() || had_non_ascii_utf8)
                    && !name.contains(['\\', '%'])
                    && !name
                        .trim_end_matches('/')
                        .split('/')
                        .any(|p| matches!(p, "" | "." | "..")),
                Error::Ambiguous
            );
            let (data, rest) = scratch.split_at_mut(len as usize);
            scratch = rest;
            let mut overflow = [0];
            let mut used = 0;
            loop {
                let out = if used == data.len() {
                    &mut overflow[..]
                } else {
                    &mut data[used..]
                };
                let n = archive_read_data(a.0, out.as_mut_ptr(), out.len());
                ensure!(n >= 0, Error::Ambiguous);
                if n == 0 {
                    break;
                }
                used += n as usize;
                ensure!(used <= len as usize, Error::Limit);
            }

            ensure!(
                used == len as usize && crc32fast::hash(data) == crc,
                Error::Ambiguous
            );
            inventory.push(json!({"index":i,"offset":offset,"name":name,"crc":crc,"bytes":len,"method":method,"packed":packed,"flags":u16::from_le_bytes(input[offset as usize+6..offset as usize+8].try_into()?),"sha":hash(&*data)}));
            ensure!(files.insert(name, &*data).is_none(), Error::Ambiguous);
        }
        ensure!(archive_read_next_header(a.0, &mut e) == 1, Error::Ambiguous);
    }
    Ok(Package { files, inventory })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    fn make_zip(entries: &[(&str, &[u8])]) -> Result<Vec<u8>> {
        let mut w = zip::ZipWriter::new(Cursor::new(vec![]));
        for (name, body) in entries {
            w.start_file(*name, zip::write::SimpleFileOptions::default())?;
            w.write_all(body)?;
        }
        Ok(w.finish()?.into_inner())
    }

    #[test]
    fn small_scratch_is_limit_not_panic() -> Result<()> {
        let raw = make_zip(&[("a.xml", &vec![b'a'; 1 << 20])])?;
        let err = unpack(&raw, &mut vec![0u8; 65536]).err().unwrap();
        assert_eq!(Error::from_anyhow(&err), Some(Error::Limit));
        Ok(())
    }

    #[test]
    fn detects_multivolume_zip_signatures() -> Result<()> {
        let err = unpack(b"PK\x07\x08rest", &mut [0u8; 1024]).err().unwrap();
        assert_eq!(Error::from_anyhow(&err), Some(Error::Multivolume));

        let mut raw = make_zip(&[("a.txt", b"hi")])?;
        let eocd = raw.windows(4).rposition(|w| w == b"PK\x05\x06").unwrap();
        raw[eocd + 4..eocd + 6].copy_from_slice(&1u16.to_le_bytes());
        let err = unpack(&raw, &mut [0u8; 1024]).err().unwrap();
        assert_eq!(Error::from_anyhow(&err), Some(Error::Multivolume));
        Ok(())
    }

    #[test]
    fn rejects_case_insensitive_duplicates_and_accepts_flagged_utf8_names() -> Result<()> {
        let dup = make_zip(&[("A.xml", b"1"), ("a.xml", b"2")])?;
        let err = unpack(&dup, &mut [0u8; 4096]).err().unwrap();
        assert_eq!(Error::from_anyhow(&err), Some(Error::Ambiguous));

        let utf8 = make_zip(&[
            ("[Content_Types].xml", b"<Types/>"),
            ("word/вложение.xml", b"<x/>"),
        ])?;
        let mut buf = vec![0u8; 8192];
        let pkg = unpack(&utf8, &mut buf)?;
        assert!(pkg.files.contains_key("word/вложение.xml"));
        // Clear UTF-8 flag bit 11 in local header -> must reject unflagged non-ASCII name.
        let mut unflagged = utf8;
        let offset = unflagged
            .windows("word/вложение.xml".len())
            .position(|w| w == "word/вложение.xml".as_bytes())
            .unwrap()
            - 30;
        unflagged[offset + 7] &= !8;
        assert!(unpack(&unflagged, &mut vec![0u8; 8192]).is_err());
        Ok(())
    }

    #[test]
    fn clears_utf8_flag_for_ascii_entries_and_preserves_inventory_flags() -> Result<()> {
        let mut raw = make_zip(&[("ascii.xml", b"<root/>")])?;
        assert!(raw.starts_with(b"PK\x03\x04"));
        // Set general-purpose bit 11 (UTF-8) on the ASCII entry local header.
        raw[7] |= 8;
        let mut buf = vec![0u8; 4096];
        let pkg = unpack(&raw, &mut buf)?;
        assert_eq!(
            pkg.files.get("ascii.xml").copied(),
            Some(b"<root/>".as_slice())
        );
        let flags = pkg.inventory[0]["flags"].as_u64().unwrap();
        assert_ne!(flags & 0x0800, 0);
        Ok(())
    }

    #[test]
    fn rejects_ascii_control_characters_in_entry_names() -> Result<()> {
        let evil = make_zip(&[("sheet\n1.xml", b"<x/>")])?;
        let err = unpack(&evil, &mut vec![0u8; 4096]).err().unwrap();
        assert_eq!(Error::from_anyhow(&err), Some(Error::Ambiguous));
        Ok(())
    }
}
