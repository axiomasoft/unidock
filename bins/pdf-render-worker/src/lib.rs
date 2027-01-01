pub mod backend;
pub mod backend_hayro;
pub mod backend_pdfium;
pub mod fonts;
mod native_visibility;
pub mod protocol;
pub mod sandbox;
pub mod text_spans;

pub(crate) const MAX_SPANS_PER_PAGE: usize = 8_192;
