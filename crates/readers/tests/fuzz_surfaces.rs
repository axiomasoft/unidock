//! 11 priority parser/framing fuzz surfaces running under a hard 32 MiB global
//! `CapAllocator`, <= 1 MiB input cap, and < 5s per-surface time budget.
use std::alloc::{GlobalAlloc, Layout, System};
use std::ptr;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

const MAX_ALLOC: usize = 32 << 20;
const MAX_INPUT: usize = 1 << 20;
const PER_SURFACE_TIMEOUT: Duration = Duration::from_secs(5);

struct FuzzCapAlloc {
    limit: usize,
    current: AtomicUsize,
    peak: AtomicUsize,
}

impl FuzzCapAlloc {
    const fn new(limit: usize) -> Self {
        Self {
            limit,
            current: AtomicUsize::new(0),
            peak: AtomicUsize::new(0),
        }
    }
    fn peak(&self) -> usize {
        self.peak.load(Ordering::Relaxed)
    }
    fn reserve(&self, add: usize) -> bool {
        let mut cur = self.current.load(Ordering::Relaxed);
        loop {
            let Some(next) = cur.checked_add(add) else {
                return false;
            };
            if next > self.limit {
                return false;
            }
            match self
                .current
                .compare_exchange_weak(cur, next, Ordering::AcqRel, Ordering::Relaxed)
            {
                Ok(_) => {
                    self.peak.fetch_max(next, Ordering::Relaxed);
                    return true;
                }
                Err(v) => cur = v,
            }
        }
    }
    fn release(&self, sub: usize) {
        self.current.fetch_sub(sub, Ordering::AcqRel);
    }
}

unsafe impl GlobalAlloc for FuzzCapAlloc {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        if !self.reserve(layout.size()) {
            return ptr::null_mut();
        }
        let p = unsafe { System.alloc(layout) };
        if p.is_null() {
            self.release(layout.size());
        }
        p
    }
    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        unsafe { System.dealloc(ptr, layout) };
        self.release(layout.size());
    }
    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        if new_size > layout.size() {
            let grow = new_size - layout.size();
            if !self.reserve(grow) {
                return ptr::null_mut();
            }
            let out = unsafe { System.realloc(ptr, layout, new_size) };
            if out.is_null() {
                self.release(grow);
            }
            out
        } else {
            let out = unsafe { System.realloc(ptr, layout, new_size) };
            if !out.is_null() {
                self.release(layout.size() - new_size);
            }
            out
        }
    }
}

#[global_allocator]
static ALLOC: FuzzCapAlloc = FuzzCapAlloc::new(MAX_ALLOC);

struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e37_79b9_7f4a_7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
        z ^ (z >> 31)
    }
    fn mutate(&mut self, seed: &[u8]) -> Vec<u8> {
        let mut out = seed.to_vec();
        if out.is_empty() {
            return vec![(self.next() & 0xff) as u8];
        }
        let ops = (self.next() % 5) + 1;
        for _ in 0..ops {
            match self.next() % 4 {
                0 => {
                    let i = (self.next() as usize) % out.len();
                    out[i] ^= 1u8 << (self.next() % 8);
                }
                1 if out.len() > 1 => {
                    let n = ((self.next() as usize) % out.len()).max(1);
                    out.truncate(n);
                }
                2 if out.len() < 4096 => {
                    out.push((self.next() & 0xff) as u8);
                }
                _ => {
                    let i = (self.next() as usize) % out.len();
                    out[i] =
                        [0u8, 0xff, b'<', b'>', b'/', b'"', b'{', b'}'][(self.next() as usize) % 8];
                }
            }
        }
        assert!(out.len() <= MAX_INPUT);
        out
    }
}

fn run_surface(name: &str, seed_u64: u64, corpus: &[&[u8]], mut f: impl FnMut(&[u8])) {
    let start = Instant::now();
    let mut rng = Rng(seed_u64);
    for seed in corpus {
        f(seed);
        for _ in 0..24 {
            let mut_bytes = rng.mutate(seed);
            f(&mut_bytes);
            assert!(
                start.elapsed() < PER_SURFACE_TIMEOUT,
                "surface {name} exceeded 5s budget"
            );
        }
    }
    assert!(
        ALLOC.peak() <= MAX_ALLOC,
        "surface {name} exceeded 32 MiB cap: {}",
        ALLOC.peak()
    );
}

#[test]
fn fuzz_all_eleven_surfaces_under_cap_allocator() {
    use unidock_reader_api::Reader;
    let mut scratch = vec![0u8; 4 << 20];
    let mut sst = vec![0u8; 2 << 20];
    let office = unidock_readers::Office::with_sst(&mut scratch, &mut sst);

    let probe_and_visit = |data: &[u8]| {
        let _ = office.probe(data);
        let _ = office.visit(data, &mut |_| Ok(()));
    };

    // 1. ZIP / libarchive surface
    run_surface(
        "zip_libarchive",
        0x1001,
        &[
            b"PK\x03\x04\x14\x00\x00\x00\x00\x00",
            b"PK\x07\x08split",
            b"PK\x05\x06\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00",
        ],
        probe_and_visit,
    );
    // 2. XLSX / XLSM OOXML surface
    run_surface(
        "xlsx_xlsm",
        0x1002,
        &[
            b"PK\x03\x04[Content_Types].xml",
            br#"<worksheet><sheetData><row r="1"><c r="A1"/></row></sheetData></worksheet>"#,
        ],
        probe_and_visit,
    );
    // 3. DOCX OOXML surface
    run_surface(
        "docx",
        0x1003,
        &[
            b"PK\x03\x04word/document.xml",
            br#"<w:document><w:body><w:p><w:r><w:t>x</w:t></w:r></w:p></w:body></w:document>"#,
        ],
        probe_and_visit,
    );
    // 4. CFB / DOC / BIFF8 surface
    run_surface(
        "cfb_doc_biff8",
        0x1004,
        &[
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1\x00\x00\x00\x00",
            b"\x09\x08\x04\x00\x00\x06\x10\x00\xbd\x00\x01\x00\x00",
        ],
        probe_and_visit,
    );
    // 5. ODS surface
    run_surface(
        "ods",
        0x1005,
        &[b"PK\x03\x04mimetypeapplication/vnd.oasis.opendocument.spreadsheet"],
        probe_and_visit,
    );
    // 6. RTF surface
    run_surface(
        "rtf",
        0x1006,
        &[
            br#"{\rtf1\ansi\deff0 {\fonttbl {\f0 Courier;}} hello}"#,
            br#"{\rtf1 {{{{{{"#,
        ],
        probe_and_visit,
    );
    // 7. GSFX (CP1251 XML archive) surface
    run_surface(
        "gsfx",
        0x1007,
        &[br#"<?xml version="1.0" encoding="windows-1251"?><Document/>"#],
        probe_and_visit,
    );
    // 8. PDF surface
    run_surface(
        "pdf",
        0x1008,
        &[
            b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF",
            b"%PDF-1.4\n[[[[[[[[[[[[[[[[]]]]]]]]]]]]]]]]",
        ],
        probe_and_visit,
    );
    // 9. XML markup & UTF-8 boundary surface
    run_surface(
        "xml_markup",
        0x1009,
        &[br#"<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><root a="1">&a;</root>"#],
        probe_and_visit,
    );
    // 10. Wire v1 / HostCommand JSON deserialization surface
    run_surface(
        "wire_v1_host_command",
        0x100a,
        &[
            br#"{"v":1,"delivery_key":"k1","external":{"kind":"d","object_key":"1","version_key":"1","occurrence":"direct"},"version_no":1,"origin":[],"acl":"a","bytes":0,"sha":"0000000000000000000000000000000000000000000000000000000000000000"}"#,
            b"{\"v\":99}",
        ],
        |data| {
            if let Ok(cmd) = serde_json::from_slice::<unidock_model::HostCommand>(data) {
                let _ = cmd.validate();
            }
        },
    );
    // 11. Address / coordinate / SST arena surface
    run_surface(
        "address_and_sst_arena",
        0x100b,
        &[b"A1", b"XFD1048576", b"XFE1", b"A0", b"hello-utf8"],
        |data| {
            if let Ok(s) = std::str::from_utf8(data) {
                let _ = unidock_model::coordinate(s);
                let _ = unidock_model::id(s);
                #[cfg(feature = "xlsx")]
                {
                    let mut local = unidock_readers::SstArena::in_memory(4096);
                    let _ = local.push(s);
                    let _ = local.get_cow(0);
                }
            }
        },
    );
}
