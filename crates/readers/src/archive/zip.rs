use anyhow::{Result, bail, ensure};
use fasynthes_model::Error;
use fasynthes_model::{EXPANDED, hash};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    ffi::{CStr, c_char, c_void},
    io::Cursor,
    ptr,
};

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
    ensure!(input.starts_with(b"PK\x03\x04"), Error::Unsupported);
    let zip = zip::ZipArchive::new(Cursor::new(input))?;
    ensure!(zip.len() <= 256, Error::Limit);
    ensure!(!zip.has_duplicate_names(), Error::Ambiguous);
    let mut dir = Vec::new();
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
    // In the sandbox's C locale libarchive cannot convert UTF-8 entry names.
    // Request raw bytes on a private copy only for GSFX. Compare the returned
    // path byte-for-byte with the directory and retain the original flags.
    let mut stream = std::borrow::Cow::Borrowed(input);
    if ["Properties.txt", "Data.xml", "Data.sign"]
        .iter()
        .all(|n| dir.iter().any(|e| e.1 == n.as_bytes()))
        && !dir.iter().any(|e| e.1 == b"[Content_Types].xml")
    {
        for (offset, name, ..) in &dir {
            if !name.is_ascii() {
                let start = usize::try_from(*offset)?;
                let header = input
                    .get(start..)
                    .and_then(|b| b.get(..30 + name.len()))
                    .ok_or_else(|| anyhow::anyhow!(Error::Ambiguous))?;
                ensure!(
                    header.starts_with(b"PK\x03\x04")
                        && header[7] & 8 != 0
                        && u16::from_le_bytes([header[26], header[27]]) as usize == name.len()
                        && header[30..] == **name,
                    Error::Ambiguous
                );
                stream.to_mut()[start + 7] &= !8;
            }
        }
    }
    let mut names = std::collections::BTreeSet::new();
    let mut files = BTreeMap::new();
    let mut inventory = vec![];
    let mut remaining = EXPANDED;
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
                names.insert(name.to_ascii_lowercase())
                    && (name.is_ascii()
                        || (matches!(stream, std::borrow::Cow::Owned(_))
                            && !name.chars().any(char::is_control)))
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
