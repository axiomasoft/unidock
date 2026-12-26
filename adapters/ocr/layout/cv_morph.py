"""Compatibility re-export shim for adapters.ocr.detection.channels.cv_morph."""

from adapters.ocr.detection.channels.cv_morph import (  # noqa: F401
    CV_SPAN_GAP_FACTOR,
    CV_SPAN_PSI_CUT_MAX,
    P_VEC_DEFAULT,
    Segment,
    _cluster_coords,
    _detect_axis_candidates,
    _extract_runs,
    _morph_close_1d_horizontal,
    _morph_open_1d_horizontal,
    _segment_prob_along_axis,
    _snap_and_join_segments,
    _token_cut_ratio,
    _transpose_bytes,
)
