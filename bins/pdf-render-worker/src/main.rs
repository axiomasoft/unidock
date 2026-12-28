//! Isolated one-shot PDF render worker (zero FS/network/DB after sandbox entry).
use anyhow::{Result, bail, ensure};
use serde_json::json;
use std::io::{stdin, stdout};
use unidock_pdf_render_worker::{
    backend::RenderBackend,
    backend_hayro::HayroBackend,
    backend_pdfium::PdfiumBuildContract,
    fonts::PdfiumCustomFontProvider,
    protocol::{PROTOCOL_VERSION, Request, ResponseMeta, read_request, write_response},
    sandbox, text_spans,
};

fn build_manifest(binary_sha: &str, backend_name: &str) -> serde_json::Value {
    let font_provider = PdfiumCustomFontProvider::embedded_default();
    let pdfium_contract = PdfiumBuildContract::default();
    json!({
        "protocol": PROTOCOL_VERSION,
        "binary_sha": binary_sha,
        "backend": backend_name,
        "pdfium_static_linked": cfg!(feature = "pdfium-static"),
        "pdfium_contract": pdfium_contract,
        "font_provider": font_provider.describe(),
        "zero_fs_syscalls": true,
        "seccomp": true,
    })
}

fn main() -> Result<()> {
    let binary_sha = unidock_model::hash(std::fs::read("/proc/self/exe")?);
    let backend = HayroBackend::new();
    let arg1 = std::env::args().nth(1);
    let landlock = sandbox::isolate()?;

    if arg1.as_deref() == Some("describe") {
        let mut manifest = build_manifest(&binary_sha, backend.name());
        manifest["landlock"] = json!(format!("{landlock:?}"));
        println!("{manifest}");
        return Ok(());
    }

    let mut reader = stdin().lock();
    let mut writer = stdout().lock();
    let (req, pdf_bytes) = read_request(&mut reader)?;

    match req {
        Request::Describe => {
            let meta = ResponseMeta {
                ok: true,
                op: "describe".into(),
                backend: backend.name().into(),
                pages: None,
                page: None,
                width: None,
                height: None,
                dpi: None,
                geometry: None,
                ink_check: None,
                native: None,
                text_spans: None,
                stripped_sig_annots: 0,
                manifest: Some(build_manifest(&binary_sha, backend.name())),
                error: None,
            };
            write_response(&mut writer, &meta, &[])?;
        }
        Request::Inventory => {
            ensure!(!pdf_bytes.is_empty(), "empty_pdf");
            let info = backend.inventory_owned(pdf_bytes)?;
            let meta = ResponseMeta {
                ok: true,
                op: "inventory".into(),
                backend: backend.name().into(),
                pages: Some(info.pages),
                page: None,
                width: None,
                height: None,
                dpi: None,
                geometry: Some(info.first_page_geometry),
                ink_check: None,
                native: None,
                text_spans: None,
                stripped_sig_annots: 0,
                manifest: None,
                error: None,
            };
            write_response(&mut writer, &meta, &[])?;
        }
        Request::Render(opts) => {
            ensure!(!pdf_bytes.is_empty(), "empty_pdf");
            let rendered = backend.render_owned(pdf_bytes, &opts)?;
            let meta = ResponseMeta {
                ok: true,
                op: "render".into(),
                backend: backend.name().into(),
                pages: None,
                page: Some(opts.page),
                width: Some(rendered.width),
                height: Some(rendered.height),
                dpi: Some(opts.dpi),
                geometry: Some(rendered.geometry),
                ink_check: rendered.ink_check,
                native: rendered.native,
                text_spans: None,
                stripped_sig_annots: rendered.stripped_sig_annots,
                manifest: None,
                error: None,
            };
            write_response(&mut writer, &meta, &rendered.png_bytes)?;
        }
        Request::TextSpans { page } => {
            ensure!(!pdf_bytes.is_empty(), "empty_pdf");
            let spans = text_spans::extract_text_spans(pdf_bytes, page)?;
            let meta = ResponseMeta {
                ok: true,
                op: "text_spans".into(),
                backend: backend.name().into(),
                pages: None,
                page,
                width: None,
                height: None,
                dpi: None,
                geometry: None,
                ink_check: None,
                native: None,
                text_spans: Some(spans),
                stripped_sig_annots: 0,
                manifest: None,
                error: None,
            };
            write_response(&mut writer, &meta, &[])?;
        }
        Request::Unknown => bail!("unsupported_op"),
    }
    Ok(())
}
