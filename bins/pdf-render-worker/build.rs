//! Optional static `libpdfium.a` build wiring (`--features pdfium-static`).
use std::env;
use std::path::PathBuf;

fn main() {
    println!("cargo:rustc-check-cfg=cfg(pdfium_linked)");
    println!("cargo:rerun-if-env-changed=UNIDOCK_PDFIUM_STATIC_LIB");
    if env::var_os("CARGO_FEATURE_PDFIUM_STATIC").is_some()
        && let Some(lib_path) = env::var_os("UNIDOCK_PDFIUM_STATIC_LIB")
    {
        let path = PathBuf::from(&lib_path);
        assert!(
            path.is_file(),
            "UNIDOCK_PDFIUM_STATIC_LIB does not exist: {}",
            path.display()
        );
        let dir = path
            .parent()
            .expect("libpdfium.a must reside in a directory");
        println!("cargo:rustc-cfg=pdfium_linked");
        println!("cargo:rustc-link-search=native={}", dir.display());
        println!("cargo:rustc-link-lib=static=pdfium");
        println!("cargo:rustc-link-lib=dylib=stdc++");
    }
}
