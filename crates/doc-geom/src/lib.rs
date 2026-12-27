//! Reversible two-branch RGB scan geometry pipeline (`transform/2`).
//!
//! Strictly outside `unidock-reader-worker`.
#![forbid(unsafe_code)]

pub mod color;
pub mod grid;
pub mod linalg;
pub mod orientation;
pub mod remap;
pub mod skew;
pub mod transform;

pub use color::{BranchAOutput, BranchBOutput, SealCandidate, run_branch_a, run_branch_b};
pub use grid::{
    DEFAULT_GRID_COLS, DEFAULT_GRID_ROWS, DEWARP_CURVATURE_GATE, GRID_ENCODING, GridInterpolation,
    GridMesh, GridQuality,
};
pub use linalg::{
    Affine2D, HOMOGRAPHY_COND2_MAX, HOMOGRAPHY_MIN_CORNER_W, Homography3x3, PerspectiveFit,
    TRAPEZOID_ANGLE_DIFF_DEG, fit_normalized_dlt, is_trapezoid_significant, ransac_homography,
};
pub use orientation::{
    GAP_ORIENTATION_AMBIGUOUS, ORIENTATION_MARGIN_MIN, ORIENTATION_VOLUME_LOCK, QuadrantDecision,
    arbitrate_quadrant, classify_header_axis_cw, glyph_nn_anisotropy_probs,
};
pub use remap::{
    GrayImage, RgbImage, box_area_downscale_gray, box_area_downscale_rgb, fused_remap_gray,
    fused_remap_gray_affine, fused_remap_rgb, mitchell_netravali_weight, needs_vector_rerender,
    upscale_crop_if_small,
};
pub use skew::{SKEW_DEAD_ZONE_DEG, SkewEstimate, estimate_skew, estimate_skew_fft, fold_to_pm45};
pub use transform::{
    BranchASummary, BranchBSummary, GAP_TRANSFORM_INVALID, NodeLevel, OrientationSummary, PointI64,
    ROUNDTRIP_THRESHOLD_PT, ResampleKernel, RoundtripReport, TransformDag, TransformKind,
    TransformNode,
};

use anyhow::Result;

#[derive(Debug, Clone)]
pub struct PageGeometryConfig {
    pub page: u64,
    pub dpi: u32,
    pub renderer_sha256: String,
    pub pdf_rotate_hint_cw: Option<u16>,
    pub volume_consensus_cw: Option<u16>,
    pub four_view_probs: Option<[f64; 4]>,
    pub layout_has_seal: bool,
    pub vertical_header_prior_cw: u16,
    pub candidate_dewarp_mesh: Option<(GridMesh, f64)>,
}

impl Default for PageGeometryConfig {
    fn default() -> Self {
        Self {
            page: 1,
            dpi: 300,
            renderer_sha256: "0".repeat(64),
            pdf_rotate_hint_cw: Some(0),
            volume_consensus_cw: None,
            four_view_probs: None,
            layout_has_seal: false,
            vertical_header_prior_cw: 270,
            candidate_dewarp_mesh: None,
        }
    }
}

#[derive(Debug, Clone)]
pub struct PageGeometryResult {
    pub branch_a: BranchAOutput,
    pub branch_b: BranchBOutput,
    pub skew: SkewEstimate,
    pub quadrant: QuadrantDecision,
    pub rectified_gray: GrayImage,
    pub dag: TransformDag,
    pub gaps: Vec<String>,
    pub dewarp_applied: bool,
    pub dewarp_rolled_back: bool,
}

/// Execute the full reversible two-branch RGB pipeline on a page image.
pub fn process_page_rgb(rgb: &RgbImage, cfg: &PageGeometryConfig) -> Result<PageGeometryResult> {
    let branch_a = run_branch_a(rgb, cfg.layout_has_seal);
    let branch_b = run_branch_b(rgb, &branch_a);
    let skew = estimate_skew(&branch_b.ocr_gray);
    let mut gaps = Vec::new();

    let w_pt = rgb.width as f64 * 72.0 / cfg.dpi as f64;
    let h_pt = rgb.height as f64 * 72.0 / cfg.dpi as f64;

    let mut dag = TransformDag {
        page: cfg.page,
        region: "page".to_string(),
        renderer: cfg.renderer_sha256.clone(),
        raw_crop: [
            0,
            0,
            (w_pt * 1e6).round() as i64,
            (h_pt * 1e6).round() as i64,
        ],
        crop: [
            0,
            0,
            (w_pt * 1e6).round() as i64,
            (h_pt * 1e6).round() as i64,
        ],
        user_unit: 1_000_000,
        rotate: cfg.pdf_rotate_hint_cw.unwrap_or(0) % 360,
        dpi: cfg.dpi as i64,
        buffer_px: [rgb.width as i64, rgb.height as i64],
        nodes: Vec::new(),
        roundtrip: RoundtripReport {
            max_error_pt: 0.0,
            threshold_pt: ROUNDTRIP_THRESHOLD_PT,
            valid: true,
            gap: None,
        },
        branch_a: BranchASummary {
            evidence_rgb_sha256: branch_a.evidence_rgb_sha256.clone(),
            chromatic_mask_ratio: branch_a.chromatic_mask_ratio,
            seal_detector_triggered: branch_a.seal_detector_triggered,
            seals_count: branch_a.seal_candidates.len(),
        },
        branch_b: BranchBSummary {
            stamp_suppressed: branch_b.stamp_suppressed,
            nmf_applied: branch_b.nmf_applied,
            bg_normalized: branch_b.bg_normalized,
            nick_lines_only: true,
        },
        orientation: OrientationSummary {
            skew_deg: skew.angle_deg,
            skew_method: skew.method.clone(),
            quadrant_cw: Some(0),
            margin_delta_p: 1.0,
            ambiguous: false,
            volume_consensus_applied: false,
        },
        polygons: Vec::new(),
    };

    let render_scale = cfg.dpi as f64 / 72.0;
    dag.push_node(TransformNode::affine(
        "n_render",
        None,
        0,
        "pdf_pt",
        "page_px",
        NodeLevel::PageRoot,
        "render",
        "CropBox intersect MediaBox, nominal DPI",
        Affine2D::scale(render_scale, render_scale),
    )?)?;

    // SO(2) Step 1: fine deskew node.
    let deskew_aff = if skew.angle_deg.abs() > 0.0 {
        Affine2D::rotate_around_center(
            -skew.angle_deg,
            (rgb.width as f64, rgb.height as f64),
            (rgb.width as f64, rgb.height as f64),
        )
    } else {
        Affine2D::identity()
    };
    dag.push_node(TransformNode::affine(
        "n_deskew",
        Some("n_render".to_string()),
        1,
        "page_px",
        "deskew_px",
        NodeLevel::PageRoot,
        "deskew",
        format!("{} angle={:.3}", skew.method, skew.angle_deg),
        deskew_aff,
    )?)?;

    // SO(2) Step 2: quadrant arbitration strictly after deskew.
    let aniso = glyph_nn_anisotropy_probs(&branch_b.ocr_gray);
    let model_probs = cfg.four_view_probs.unwrap_or([0.85, 0.05, 0.05, 0.05]);
    let quadrant = arbitrate_quadrant(
        model_probs,
        aniso,
        cfg.pdf_rotate_hint_cw,
        cfg.volume_consensus_cw,
    );
    if let Some(gap) = &quadrant.gap {
        gaps.push(gap.clone());
    }
    let q_cw = quadrant.quadrant_cw.unwrap_or(0);
    dag.push_node(TransformNode::affine(
        "n_quadrant",
        Some("n_deskew".to_string()),
        2,
        "deskew_px",
        "upright_px",
        NodeLevel::PageRoot,
        "quadrant",
        format!("cw={q_cw} dp={:.3}", quadrant.margin_delta_p),
        Affine2D::rotate_around_center(
            q_cw as f64,
            (rgb.width as f64, rgb.height as f64),
            (rgb.width as f64, rgb.height as f64),
        ),
    )?)?;

    // Optional gated dewarp with automatic Jacobian/straightness rollback.
    let mut dewarp_applied = false;
    let mut dewarp_rolled_back = false;
    if let Some((mesh, straightness_ratio)) = &cfg.candidate_dewarp_mesh {
        let curvature = mesh.median_relative_curvature();
        if curvature > DEWARP_CURVATURE_GATE {
            let quality = mesh.validate_quality(*straightness_ratio);
            if quality.passed {
                dewarp_applied = true;
                dag.push_node(TransformNode {
                    id: "n_dewarp".to_string(),
                    parent: Some("n_quadrant".to_string()),
                    depth: 3,
                    source: "upright_px".to_string(),
                    target: "dewarp_px".to_string(),
                    level: NodeLevel::PageRoot,
                    op: "dewarp_grid_mesh".to_string(),
                    provenance: format!("curvature={curvature:.5}"),
                    resample_kernel: ResampleKernel::MitchellNetravali,
                    kind: TransformKind::GridMesh {
                        mesh: mesh.clone(),
                        quality,
                        rolled_back: false,
                    },
                })?;
            } else {
                dewarp_rolled_back = true;
                gaps.push("dewarp_rolled_back".to_string());
                dag.push_node(TransformNode {
                    id: "n_dewarp_rb".to_string(),
                    parent: Some("n_quadrant".to_string()),
                    depth: 3,
                    source: "upright_px".to_string(),
                    target: "upright_px".to_string(),
                    level: NodeLevel::PageRoot,
                    op: "dewarp_rollback".to_string(),
                    provenance: format!(
                        "folded={} straight={:.3}",
                        quality.folded_cells, quality.straightness_ratio
                    ),
                    resample_kernel: ResampleKernel::None,
                    kind: TransformKind::GridMesh {
                        mesh: mesh.clone(),
                        quality,
                        rolled_back: true,
                    },
                })?;
            }
        }
    }

    dag.orientation = OrientationSummary {
        skew_deg: skew.angle_deg,
        skew_method: skew.method.clone(),
        quadrant_cw: quadrant.quadrant_cw,
        margin_delta_p: quadrant.margin_delta_p,
        ambiguous: quadrant.ambiguous,
        volume_consensus_applied: quadrant.volume_consensus_applied,
    };

    let rt = dag.verify_roundtrip(w_pt, h_pt);
    if !rt.valid {
        gaps.push(GAP_TRANSFORM_INVALID.to_string());
    }

    // Build pixel-space remap DAG (excluding the initial pt->px render scaling node).
    let mut px_dag = dag.clone();
    px_dag.nodes.retain(|n| n.id != "n_render");
    let rectified_gray = fused_remap_gray(&branch_b.ocr_gray, &px_dag, rgb.width, rgb.height)?;

    Ok(PageGeometryResult {
        branch_a,
        branch_b,
        skew,
        quadrant,
        rectified_gray,
        dag,
        gaps,
        dewarp_applied,
        dewarp_rolled_back,
    })
}
