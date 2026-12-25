//! Static `libpdfium.a` build contract and optional FFI bindings (`--features pdfium-static`).
use serde::{Deserialize, Serialize};

/// Reproducible offline build contract for static `libpdfium.a` without V8/XFA.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PdfiumBuildContract {
    pub chromium_min_branch: u32,
    pub license: String,
    pub pdf_enable_v8: bool,
    pub pdf_enable_xfa: bool,
    pub cfi_enabled: bool,
    pub full_relro: bool,
    pub annot_oc_patch_required: bool,
    pub zero_fs_font_provider: bool,
    pub linked_in_this_binary: bool,
    pub fallback_backend: String,
}

impl Default for PdfiumBuildContract {
    fn default() -> Self {
        Self {
            chromium_min_branch: 8179,
            license: "Apache-2.0 OR BSD-3-Clause".into(),
            pdf_enable_v8: false,
            pdf_enable_xfa: false,
            cfi_enabled: true,
            full_relro: true,
            annot_oc_patch_required: true,
            zero_fs_font_provider: true,
            linked_in_this_binary: cfg!(feature = "pdfium-static"),
            fallback_backend: "hayro-0.7.1-zero-fs".into(),
        }
    }
}

#[cfg(feature = "pdfium-static")]
pub mod ffi {
    use core::ffi::{c_char, c_int, c_void};

    #[repr(C)]
    pub struct FpdfLibraryConfig {
        pub version: c_int,
        pub user_font_paths: *const *const c_char,
        pub isolate: *mut c_void,
        pub v8_embedder_slot: u32,
        pub platform: *mut c_void,
    }

    unsafe extern "C" {
        pub fn FPDF_InitLibraryWithConfig(config: *const FpdfLibraryConfig);
        pub fn FPDF_DestroyLibrary();
        pub fn FPDF_LoadMemDocument64(
            data_buf: *const c_void,
            size: usize,
            password: *const c_char,
        ) -> *mut c_void;
        pub fn FPDF_CloseDocument(document: *mut c_void);
        pub fn FPDF_GetPageCount(document: *mut c_void) -> c_int;
        pub fn FPDF_LoadPage(document: *mut c_void, page_index: c_int) -> *mut c_void;
        pub fn FPDF_ClosePage(page: *mut c_void);
        pub fn FPDF_SetSystemFontInfo(font_info: *mut c_void);
        pub fn FPDFText_HasUnicodeMapError(text_page: *mut c_void, index: c_int) -> c_int;
    }
}
