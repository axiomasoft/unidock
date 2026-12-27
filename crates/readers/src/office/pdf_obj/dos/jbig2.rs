//! JBIG2 segment header prescanner (ITU-T T.88) for DoS & lossy symbol substitution detection.

use super::super::*;
use super::budget::{JBIG2_L2_CONFIDENCE_CAP, JBIG2_MAX_PIXELS, JBIG2_MAX_SEGMENTS};

#[derive(Debug, Clone, Default)]
pub(crate) struct Jbig2Audit {
    pub segment_count: usize,
    pub has_symbol_dict: bool,
    pub has_text_region: bool,
    pub has_refinement: bool,
    pub lossy_substitution_risk: bool,
    pub l2_confidence_cap: Option<f64>,
}

fn scan_jbig2_segments(data: &[u8], audit: &mut Jbig2Audit) -> Result<()> {
    let mut pos = 0usize;
    while pos + 5 <= data.len() {
        let flags = data[pos + 4];
        let seg_type = flags & 0x3F;
        let page_assoc_long = (flags & 0x40) != 0;
        let retained_short = (flags & 0x80) == 0;
        let seg_num = u32::from_be_bytes([data[pos], data[pos + 1], data[pos + 2], data[pos + 3]]);
        pos += 5;

        let ref_count: usize;
        if pos >= data.len() {
            break;
        }
        let first_rc = data[pos];
        let rc_prefix = first_rc >> 5;
        if rc_prefix <= 4 {
            ref_count = usize::from(rc_prefix);
            pos += 1;
        } else if rc_prefix == 7 {
            if pos + 4 > data.len() {
                break;
            }
            let raw_rc = u32::from_be_bytes([
                data[pos] & 0x1F,
                data[pos + 1],
                data[pos + 2],
                data[pos + 3],
            ]);
            ref_count = usize::try_from(raw_rc).map_err(|_| anyhow::anyhow!(Error::Limit))?;
            ensure!(ref_count <= JBIG2_MAX_SEGMENTS, Error::Limit);
            let retain_bytes = ref_count.saturating_add(1).div_ceil(8);
            pos = pos.saturating_add(4 + retain_bytes);
        } else {
            // ITU-T T.88 §7.2.4 reserves values 5 and 6 in the 3-bit referred-to count prefix.
            bail!(Error::Ambiguous);
        }
        let ref_size = if seg_num <= 256 {
            1
        } else if seg_num <= 65_536 {
            2
        } else {
            4
        };
        let skip_refs = ref_count.saturating_mul(ref_size);
        let page_assoc_len = if page_assoc_long { 4 } else { 1 };
        if !retained_short {
            // Long form retained count handled above.
        }
        pos = pos.saturating_add(skip_refs + page_assoc_len);
        if pos + 4 > data.len() {
            break;
        }
        let seg_data_len =
            u32::from_be_bytes([data[pos], data[pos + 1], data[pos + 2], data[pos + 3]]);
        pos += 4;

        audit.segment_count += 1;
        ensure!(audit.segment_count <= JBIG2_MAX_SEGMENTS, Error::Limit);
        match seg_type {
            0 => audit.has_symbol_dict = true,
            4 | 6 | 7 => audit.has_text_region = true,
            40 | 42 | 43 => audit.has_refinement = true,
            _ => {}
        }
        if seg_type == 51 || seg_data_len == u32::MAX {
            break;
        }
        let next = pos.saturating_add(seg_data_len as usize);
        if next <= pos || next > data.len() {
            break;
        }
        pos = next;
    }
    Ok(())
}

/// Prescans JBIG2 image dimensions and segment headers before any C++/image decoder runs.
pub(crate) fn prescan_jbig2(
    stream: &Stream<'_>,
    width: u64,
    height: u64,
    globals: Option<&[u8]>,
) -> Result<Jbig2Audit> {
    let pixels = width.saturating_mul(height);
    ensure!(pixels <= JBIG2_MAX_PIXELS, Error::Limit);
    let mut audit = Jbig2Audit::default();
    if let Some(g) = globals {
        scan_jbig2_segments(g, &mut audit)?;
    }
    let raw = stream.raw_data();
    scan_jbig2_segments(&raw, &mut audit)?;
    if audit.has_symbol_dict && (audit.has_text_region || audit.has_refinement) {
        audit.lossy_substitution_risk = true;
        audit.l2_confidence_cap = Some(JBIG2_L2_CONFIDENCE_CAP);
    }
    Ok(audit)
}
