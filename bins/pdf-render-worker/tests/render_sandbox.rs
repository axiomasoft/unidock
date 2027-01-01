//! Sandbox isolation and live subprocess end-to-end tests for `pdf-render-worker`.
use lopdf::{Document, Stream as LStream, dictionary};
use serde_json::{Value, json};
use std::io::{Read, Write};
use std::process::{Command, Stdio};
use unidock_pdf_render_worker::sandbox::{X32_SYSCALL_BIT, apply_seccomp};

fn sample_pdf(stream: &[u8], rotation: i64) -> Vec<u8> {
    let mut doc = Document::with_version("1.7");
    let font = doc.add_object(dictionary! {
        "Type" => "Font",
        "Subtype" => "Type1",
        "BaseFont" => "Helvetica",
    });
    let background = doc.add_object(LStream::new(
        dictionary! {
            "Type" => "XObject",
            "Subtype" => "Image",
            "Width" => 2,
            "Height" => 2,
            "ColorSpace" => "DeviceGray",
            "BitsPerComponent" => 8,
        },
        vec![0; 4],
    ));
    let content = doc.add_object(LStream::new(dictionary! {}, stream.to_vec()));
    let sig_annot = doc.add_object(dictionary! {
        "Type" => "Annot",
        "Subtype" => "Widget",
        "FT" => "Sig",
        "Rect" => vec![40.into(), 40.into(), 120.into(), 80.into()],
    });
    let page = doc.add_object(dictionary! {
        "Type" => "Page",
        "MediaBox" => vec![0.into(), 0.into(), 540.into(), 260.into()],
        "Rotate" => rotation,
        "Resources" => dictionary! {
            "Font" => dictionary! { "F1" => font },
            "XObject" => dictionary! { "Background" => background },
            "ExtGState" => dictionary! { "Blend" => dictionary! { "BM" => "Screen" } },
        },
        "Contents" => content,
        "Annots" => vec![sig_annot.into()],
    });
    let pages = doc.add_object(dictionary! {
        "Type" => "Pages",
        "Kids" => vec![page.into()],
        "Count" => 1,
    });
    doc.objects
        .get_mut(&page)
        .unwrap()
        .as_dict_mut()
        .unwrap()
        .set("Parent", pages);
    let catalog = doc.add_object(dictionary! {
        "Type" => "Catalog",
        "Pages" => pages,
    });
    doc.trailer.set("Root", catalog);
    let mut raw = Vec::new();
    doc.save_to(&mut raw).unwrap();
    raw
}

fn call_worker(header: Value, pdf_bytes: &[u8]) -> (Value, Vec<u8>) {
    let bin = env!("CARGO_BIN_EXE_pdf-render-worker");
    let mut child = Command::new(bin)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn pdf-render-worker");
    let mut stdin = child.stdin.take().unwrap();
    let hdr_bytes = serde_json::to_vec(&header).unwrap();
    stdin
        .write_all(&(hdr_bytes.len() as u32).to_be_bytes())
        .unwrap();
    stdin.write_all(&hdr_bytes).unwrap();
    if !pdf_bytes.is_empty() {
        stdin.write_all(pdf_bytes).unwrap();
    }
    drop(stdin);

    let mut stdout = child.stdout.take().unwrap();
    let mut len_buf = [0u8; 4];
    stdout.read_exact(&mut len_buf).expect("read meta len");
    let meta_len = u32::from_be_bytes(len_buf) as usize;
    let mut meta_buf = vec![0u8; meta_len];
    stdout.read_exact(&mut meta_buf).expect("read meta body");
    let meta: Value = serde_json::from_slice(&meta_buf).expect("parse meta json");

    stdout.read_exact(&mut len_buf).expect("read png len");
    let png_len = u32::from_be_bytes(len_buf) as usize;
    let mut png_buf = vec![0u8; png_len];
    if png_len > 0 {
        stdout.read_exact(&mut png_buf).expect("read png body");
    }
    let output = child.wait_with_output().expect("wait child");
    assert!(
        output.status.success(),
        "pdf-render-worker failed: {:?}",
        String::from_utf8_lossy(&output.stderr)
    );
    (meta, png_buf)
}

fn fork_and_wait(child_fn: impl FnOnce() -> i32) -> (Option<i32>, Option<i32>) {
    let pid = unsafe { libc::fork() };
    assert!(pid >= 0, "fork failed");
    if pid == 0 {
        let code = child_fn();
        unsafe { libc::_exit(code) };
    }
    let mut status: libc::c_int = 0;
    let rc = unsafe { libc::waitpid(pid, &mut status, 0) };
    assert_eq!(rc, pid, "waitpid failed");
    if libc::WIFSIGNALED(status) {
        (None, Some(libc::WTERMSIG(status)))
    } else if libc::WIFEXITED(status) {
        (Some(libc::WEXITSTATUS(status)), None)
    } else {
        (None, None)
    }
}

fn assert_killed_by_sigsys(f: impl FnOnce()) {
    let (_exit, sig) = fork_and_wait(|| {
        if apply_seccomp().is_err() {
            return 99;
        }
        f();
        0
    });
    assert_eq!(sig, Some(libc::SIGSYS), "expected SIGSYS, got sig={sig:?}");
}

#[test]
fn seccomp_blocks_fs_net_exec_and_x32() {
    assert_killed_by_sigsys(|| unsafe {
        libc::syscall(
            libc::SYS_openat,
            libc::AT_FDCWD,
            c"/etc/passwd".as_ptr(),
            libc::O_RDONLY,
            0,
        );
    });
    assert_killed_by_sigsys(|| unsafe {
        libc::syscall(libc::SYS_socket, libc::AF_INET, libc::SOCK_STREAM, 0);
    });
    assert_killed_by_sigsys(|| unsafe {
        libc::syscall(libc::SYS_execve, 0, 0, 0);
    });
    assert_killed_by_sigsys(|| unsafe {
        libc::syscall((X32_SYSCALL_BIT | (libc::SYS_getpid as u32)) as libc::c_long);
    });
    assert_killed_by_sigsys(|| unsafe {
        libc::mmap(
            std::ptr::null_mut(),
            4096,
            libc::PROT_READ | libc::PROT_EXEC,
            libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
            -1,
            0,
        );
    });
    assert_killed_by_sigsys(|| unsafe {
        let p = libc::mmap(
            std::ptr::null_mut(),
            4096,
            libc::PROT_READ | libc::PROT_WRITE,
            libc::MAP_PRIVATE | libc::MAP_ANONYMOUS,
            -1,
            0,
        );
        if p != libc::MAP_FAILED {
            libc::mprotect(p, 4096, libc::PROT_READ | libc::PROT_EXEC);
        }
    });
}

#[test]
fn worker_describe_inventory_and_render_zero_fs() {
    let bin = env!("CARGO_BIN_EXE_pdf-render-worker");
    let desc_out = Command::new(bin).arg("describe").output().unwrap();
    assert!(desc_out.status.success());
    let desc: Value = serde_json::from_slice(&desc_out.stdout).unwrap();
    assert_eq!(desc["protocol"], "pdf-render/1");
    assert_eq!(desc["zero_fs_syscalls"], true);
    assert_eq!(desc["font_provider"]["fontconfig_disabled"], true);

    let pdf = sample_pdf(
        b"0 0 0 RG 2 w 40 40 200 100 re S BT /F1 18 Tf 60 90 Td (Hello 123) Tj ET",
        0,
    );
    let (inv, png_empty) = call_worker(json!({"op": "inventory", "pdf_bytes": pdf.len()}), &pdf);
    assert_eq!(inv["ok"], true);
    assert_eq!(inv["pages"], 1);
    assert!(png_empty.is_empty());

    // 150 DPI preview with ink_check, native audit, and annotation stripping
    let (meta, png) = call_worker(
        json!({
            "op": "render",
            "pdf_bytes": pdf.len(),
            "page": 1,
            "dpi": 150,
            "strip_annotations": true,
            "extract_native": true,
            "ink_check": true,
        }),
        &pdf,
    );
    assert_eq!(meta["ok"], true);
    assert_eq!(meta["stripped_sig_annots"], 1);
    assert!(png.starts_with(b"\x89PNG\r\n\x1a\n"));
    assert!(meta["ink_check"]["dark_pixels"].as_u64().unwrap() > 0);
    assert!(
        meta["native"]["visible"]
            .as_str()
            .unwrap()
            .contains("Hello 123")
    );

    // Bounded tile render
    let (tile_meta, tile_png) = call_worker(
        json!({
            "op": "render",
            "pdf_bytes": pdf.len(),
            "page": 1,
            "dpi": 150,
            "tile": [10, 10, 128, 96],
            "strip_annotations": false,
            "extract_native": false,
            "ink_check": true,
        }),
        &pdf,
    );
    assert_eq!(tile_meta["width"], 128);
    assert_eq!(tile_meta["height"], 96);
    assert!(tile_png.starts_with(b"\x89PNG\r\n\x1a\n"));
}

fn native(stream: &[u8], rotation: i64) -> Value {
    native_at(stream, rotation, 200)
}

fn native_at(stream: &[u8], rotation: i64, dpi: u32) -> Value {
    let pdf = sample_pdf(stream, rotation);
    let (meta, _) = call_worker(
        json!({
            "op": "render",
            "pdf_bytes": pdf.len(),
            "page": 1,
            "dpi": dpi,
            "extract_native": true,
        }),
        &pdf,
    );
    assert_eq!(meta["ok"], true);
    meta["native"].clone()
}

#[test]
fn native_orders_one_column_by_page_geometry() {
    let result = native(
        b"BT /F1 34 Tf 50 60 Td (998) Tj ET BT /F1 34 Tf 50 130 Td (7214.25) Tj ET",
        0,
    );
    assert_eq!(result["visible"], "7214.25 998");
    assert_eq!(result["hidden"], "");
    assert_eq!(result["glyph_count"], 10);
}

#[test]
fn native_separates_invisible_and_clip_only_text_across_graphics_states() {
    let result = native(
        b"BT /F1 34 Tf 50 60 Td (998) Tj ET
          q BT /F1 34 Tf 3 Tr 50 170 Td (hidden) Tj ET Q
          q BT /F1 34 Tf 7 Tr 50 100 Td (clip) Tj ET Q
          BT /F1 34 Tf 50 130 Td (214 306) Tj ET",
        0,
    );
    assert_eq!(result["visible"], "214 306 998");
    assert_eq!(result["hidden"], "hidden clip");
    assert_eq!(result["glyph_count"], 20);
}

#[test]
fn native_abstains_on_columns_overlaps_and_rotated_text() {
    for (stream, rotation) in [
        ("BT /F1 34 Tf 50 60 Td (A) Tj 300 70 Td (B) Tj ET", 0),
        ("BT /F1 34 Tf 50 60 Td (A) Tj 0 2 Td (B) Tj ET", 0),
        ("BT /F1 34 Tf 50 60 Td (A) Tj 0 70 Td (B) Tj ET", 90),
        ("BT /F1 34 Tf 0 1 -1 0 50 60 Tm (AB) Tj ET", 0),
        ("BT /F1 34 Tf 550 60 Td (AB) Tj ET", 0),
        ("1 g BT /F1 34 Tf 50 60 Td (AB) Tj ET", 0),
        ("0 0 1 1 re W n BT /F1 34 Tf 50 60 Td (AB) Tj ET", 0),
        ("BT /F1 34 Tf 50 60 Td (AB) Tj ET 1 g 0 0 540 260 re f", 0),
    ] {
        let result = native(stream.as_bytes(), rotation);
        assert_eq!(result["visible"], "");
        assert_eq!(result["hidden"], "");
        assert_eq!(result["glyph_count"], 2);
    }
}

#[test]
fn native_uses_transformed_positions_and_preserves_duplicate_lines() {
    let result = native(
        b"BT /F1 34 Tf 50 110 Td (000523) Tj ET
          q 1 0 0 1 0 150 cm BT /F1 34 Tf 50 40 Td [(214 306)] TJ ET Q
          BT /F1 34 Tf 50 40 Td (000523) Tj ET",
        0,
    );
    assert_eq!(result["visible"], "214 306 000523 000523");
    assert_eq!(result["hidden"], "");
    assert_eq!(result["glyph_count"], 19);
}

#[test]
fn native_declines_painted_backgrounds_and_uncertain_blending() {
    for (name, commands) in [
        (
            "overlapping glyphs",
            "BT /F1 6 Tf -3.3 Tc 50 130 Td (123456789) Tj ET",
        ),
        (
            "light on light",
            "0.99 g 0 0 540 260 re f BT /F1 6 Tf 50 130 Td (123456789) Tj ET",
        ),
        (
            "low contrast on white",
            "0.99 g BT /F1 6 Tf 50 130 Td (123456789) Tj ET",
        ),
        (
            "partial fill",
            "0 g 50 130 10 5 re f BT /F1 12 Tf 50 130 Td (123456789) Tj ET",
        ),
        (
            "transformed fill",
            "q 1 0 0 1 50 130 cm 0 0 80 10 re f Q BT /F1 12 Tf 50 130 Td (123456789) Tj ET",
        ),
        (
            "stroke",
            "15 w 0 133 m 120 133 l S BT /F1 12 Tf 50 130 Td (123456789) Tj ET",
        ),
        (
            "image",
            "q 540 0 0 260 0 0 cm /Background Do Q BT /F1 6 Tf 50 130 Td (123456789) Tj ET",
        ),
        (
            "screen",
            "/Blend gs BT /F1 6 Tf 50 130 Td (123456789) Tj ET",
        ),
    ] {
        let result = native(commands.as_bytes(), 0);
        assert_eq!(result["visible"], "", "{name}");
        assert_eq!(result["glyph_count"], 9);
        assert_eq!(result["hidden"], "");
    }
    let long = format!(
        "0 g 0 0 540 260 re f BT /F1 2 Tf 50 130 Td ({}) Tj ET",
        "0123456789".repeat(21)
    );
    let result = native(long.as_bytes(), 0);
    assert_eq!(result["visible"], "");
    assert_eq!(result["glyph_count"], 210);
}

#[test]
fn native_retains_text_separate_from_previous_artwork() {
    let result = native(
        b"0 g 0 0 40 40 re f q 50 0 0 40 360 200 cm /Background Do Q
          1 w 40 40 200 100 re S BT /F1 18 Tf 60 90 Td (Hello 123) Tj ET",
        0,
    );
    assert_eq!(result["visible"], "Hello 123");
}

#[test]
fn native_declines_subpixel_text_even_next_to_visible_ink() {
    for dpi in [72, 150, 200] {
        for suffix in ["", " BT /F1 6 Tf 49 90 Td (987) Tj ET"] {
            let text = format!("BT /F1 0.05 Tf 50 130 Td (123456789) Tj ET{suffix}");
            let result = native_at(text.as_bytes(), 0, dpi);
            assert_eq!(result["visible"], "", "dpi={dpi}");
            assert!(result["glyph_count"].as_u64().unwrap() >= 9);
        }
    }
}
