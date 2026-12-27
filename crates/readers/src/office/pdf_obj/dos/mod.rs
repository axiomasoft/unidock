//! PDF DoS budgets, bounded stream decompression, and JBIG2 segment prescan.

mod budget;
mod filters;
mod jbig2;

#[allow(unused_imports)]
pub(crate) use budget::{
    CHANNEL_A_MAX_SEGMENTS, DocInflateBudget, FLATE_MAX_CHAIN, FLATE_MAX_DOC_BYTES,
    FLATE_MAX_DOC_BYTES_PROD, FLATE_MAX_RATIO, FLATE_MAX_RATIO_1BIT, FLATE_MAX_STREAM_BYTES,
    GSTATE_MAX_DEPTH, JBIG2_L2_CONFIDENCE_CAP, JBIG2_MAX_PIXELS, JBIG2_MAX_SEGMENTS, OC_MAX_DEPTH,
    OPS_MAX_CAD, OPS_MAX_PAGE, VECTOR_MAX_SEGMENTS, XOBJ_MAX_DEPTH, XOBJ_MAX_TOTAL_INVOCATIONS,
    has_trailer_encrypt,
};
pub(crate) use filters::decode_stream_bounded;
#[allow(unused_imports)]
pub(crate) use jbig2::{Jbig2Audit, prescan_jbig2};
