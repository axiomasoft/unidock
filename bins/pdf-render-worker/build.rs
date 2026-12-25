//! Optional static `libpdfium.a` build wiring (`--features pdfium-static`).
use std::env;
use std::path::PathBuf;

fn main() {
    println!("cargo:rerun-if-env-changed=UNIDOCK_PDFIUM_STATIC_LIB");
    if env::var_os("CARGO_FEATURE_PDFIUM_STATIC").is_some() {
        let lib_path = env::var("UNIDOCK_PDFIUM_STATIC_LIB").unwrap_or_else(|_| {
            panic!(
                "feature pdfium-static requires UNIDOCK_PDFIUM_STATIC_LIB pointing to libpdfium.a"
            );
        });
        let path = PathBuf::from(&lib_path);
        assert!(
            path.is_file(),
            "UNIDOCK_PDFIUM_STATIC_LIB does not exist: {}",
            path.display()
        );
        let dir = path
            .parent()
            .expect("libpdfium.a must reside in a directory");
        println!("cargo:rustc-link-search=native={}", dir.display());
        println!("cargo:rustc-link-lib=static=pdfium");
        println!("cargo:rustc-link-lib=dylib=stdc++");
    }
}
