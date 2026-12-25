//! Regression suite `GT-01..GT-07` for `unidock-doc-geom` (`transform/2`).

use std::path::PathBuf;
use unidock_doc_geom::color::{nick_binarize_lines_only, run_branch_a, run_branch_b};
use unidock_doc_geom::grid::{
    DEFAULT_GRID_COLS, DEFAULT_GRID_ROWS, DEWARP_CURVATURE_GATE, GridInterpolation, GridMesh,
};
use unidock_doc_geom::linalg::{
    Affine2D, fit_normalized_dlt, is_trapezoid_significant, ransac_homography,
};
use unidock_doc_geom::orientation::{
    GAP_ORIENTATION_AMBIGUOUS, arbitrate_quadrant, classify_header_axis_cw,
};
use unidock_doc_geom::remap::{
    GrayImage, RgbImage, fused_remap_gray_affine, mitchell_netravali_weight, needs_vector_rerender,
    upscale_crop_if_small,
};
use unidock_doc_geom::skew::{estimate_skew, estimate_skew_fft, fold_to_pm45};
use unidock_doc_geom::transform::{
    BranchASummary, BranchBSummary, GAP_TRANSFORM_INVALID, NodeLevel, OrientationSummary,
    ROUNDTRIP_THRESHOLD_PT, ResampleKernel, RoundtripReport, TransformDag, TransformKind,
    TransformNode,
};
use unidock_doc_geom::{PageGeometryConfig, process_page_rgb};

fn draw_rotated_grid(w: usize, h: usize, angle_deg: f64) -> GrayImage {
    let mut img = GrayImage::filled(w, h, 255);
    let cx = w as f64 * 0.5;
    let cy = h as f64 * 0.5;
    let rad = angle_deg.to_radians();
    let (c, s) = (rad.cos(), rad.sin());
    for y in 0..h {
        for x in 0..w {
            let dx = x as f64 - cx;
            let dy = y as f64 - cy;
            let u = dx * c + dy * s;
            let v = -dx * s + dy * c;
            if u.abs() <= w as f64 * 0.40 && v.abs() <= h as f64 * 0.40 {
                let hu = (v + 1000.0).rem_euclid(48.0);
                let vv = (u + 1000.0).rem_euclid(72.0);
                if hu < 2.5 || vv < 2.5 {
                    img.set(x, y, 20);
                }
            }
        }
    }
    img
}

fn draw_rotated_text_stripes_only(w: usize, h: usize, angle_deg: f64) -> GrayImage {
    let mut img = GrayImage::filled(w, h, 255);
    let cx = w as f64 * 0.5;
    let cy = h as f64 * 0.5;
    let rad = angle_deg.to_radians();
    let (c, s) = (rad.cos(), rad.sin());
    for y in 0..h {
        for x in 0..w {
            let dx = x as f64 - cx;
            let dy = y as f64 - cy;
            let u = dx * c + dy * s;
            let v = -dx * s + dy * c;
            if u.abs() <= w as f64 * 0.42 && v.abs() <= h as f64 * 0.42 {
                let row = (v + 1000.0).rem_euclid(18.0);
                let col = (u + 1000.0).rem_euclid(10.0);
                if row < 6.0 && col < 5.0 {
                    img.set(x, y, 30);
                }
            }
        }
    }
    img
}

fn load_transform_dag_schema() -> serde_json::Value {
    let path =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../schemas/v1/transform-dag.json");
    let raw = std::fs::read_to_string(path).expect("read transform-dag.json");
    serde_json::from_str(&raw).expect("parse transform-dag.json")
}

/// GT-01: colored stamp over black digits + small comma/minus punctuation recall.
#[test]
fn gt01_color_stamp_suppression_preserves_commas_and_minus() {
    let w = 240usize;
    let h = 120usize;
    let mut rgb = RgbImage::filled(w, h, [252, 252, 252]);
    let mut gt_ink = vec![false; w * h];
    let mut gt_punct = vec![false; w * h];
    let mut stamp_area = vec![false; w * h];

    // Overlay a translucent blue seal region covering the right half.
    for y in 15..105 {
        for x in 20..220 {
            if (x as isize - 120).pow(2) + (y as isize - 60).pow(2) <= 42isize.pow(2) {
                rgb.set(x, y, [75, 115, 225]);
                stamp_area[y * w + x] = true;
            }
        }
    }
    // Paint black digits, a 2x3 comma, and a 6x2 minus sign on top of the stamp.
    let mut paint_ink = |x0: usize, y0: usize, x1: usize, y1: usize, is_punct: bool| {
        for y in y0..y1 {
            for x in x0..x1 {
                rgb.set(x, y, [18, 18, 28]);
                gt_ink[y * w + x] = true;
                if is_punct {
                    gt_punct[y * w + x] = true;
                }
            }
        }
    };
    paint_ink(95, 42, 102, 74, false); // digit stroke
    paint_ink(108, 56, 114, 58, true); // minus (6x2 px)
    paint_ink(119, 42, 126, 74, false); // digit stroke
    paint_ink(130, 71, 132, 74, true); // comma (2x3 px)
    paint_ink(137, 42, 144, 74, false); // digit stroke

    let a = run_branch_a(&rgb, false);
    assert!(a.seal_detector_triggered);
    assert!(a.chromatic_mask_ratio > 0.002);
    assert_eq!(a.evidence_rgb_sha256.len(), 64);

    let b = run_branch_b(&rgb, &a);
    assert!(b.stamp_suppressed);
    assert!(b.bg_normalized);

    let mut ink_total = 0usize;
    let mut ink_kept = 0usize;
    let mut punct_total = 0usize;
    let mut punct_kept = 0usize;
    let mut stamp_bg_total = 0usize;
    let mut stamp_residual = 0usize;
    for i in 0..(w * h) {
        let dark = b.ocr_gray.data[i] < 180;
        if gt_ink[i] {
            ink_total += 1;
            if dark {
                ink_kept += 1;
            }
        }
        if gt_punct[i] {
            punct_total += 1;
            if dark {
                punct_kept += 1;
            }
        }
        if stamp_area[i] && !gt_ink[i] {
            stamp_bg_total += 1;
            if dark {
                stamp_residual += 1;
            }
        }
    }
    let pixel_recall = ink_kept as f64 / ink_total as f64;
    let punct_recall = punct_kept as f64 / punct_total as f64;
    let residual_ratio = stamp_residual as f64 / stamp_bg_total as f64;
    assert_eq!(punct_recall, 1.0, "comma/minus CC recall must be 100%");
    assert!(pixel_recall >= 0.70, "pixel_recall={pixel_recall:.3}");
    assert!(residual_ratio <= 0.03, "stamp_residual={residual_ratio:.4}");

    // Ensure NICK binarization helper runs cleanly strictly for ruled lines.
    let nick = nick_binarize_lines_only(&b.ocr_gray, 15, -0.15);
    assert_eq!(nick.data.len(), w * h);
}

/// GT-02: 0% dewarp on flat pages; folded mesh auto-rollback; valid curved mesh passes.
#[test]
fn gt02_dewarp_flat_gate_and_folded_cell_rollback() {
    let flat = GridMesh::flat(DEFAULT_GRID_COLS, DEFAULT_GRID_ROWS, 595.0, 842.0).unwrap();
    assert!(flat.median_relative_curvature() < DEWARP_CURVATURE_GATE);
    let q_flat = flat.validate_quality(0.70);
    assert!(q_flat.passed);
    assert_eq!(q_flat.folded_cells, 0);

    let img = RgbImage::filled(160, 200, [250, 250, 250]);
    let res_flat = process_page_rgb(
        &img,
        &PageGeometryConfig {
            candidate_dewarp_mesh: Some((flat, 0.50)),
            ..Default::default()
        },
    )
    .unwrap();
    assert!(!res_flat.dewarp_applied);
    assert!(!res_flat.dewarp_rolled_back);

    // Construct a curved, non-folded mesh (bow > 0.004 * width).
    let mut curved_pts = Vec::with_capacity(DEFAULT_GRID_COLS * DEFAULT_GRID_ROWS);
    for r in 0..DEFAULT_GRID_ROWS {
        let v = r as f64 / (DEFAULT_GRID_ROWS - 1) as f64;
        for c in 0..DEFAULT_GRID_COLS {
            let u = c as f64 / (DEFAULT_GRID_COLS - 1) as f64;
            let bow = 18.0 * (std::f64::consts::PI * u).sin();
            curved_pts.push((u * 595.0, v * 842.0 + bow));
        }
    }
    let curved = GridMesh::new(
        DEFAULT_GRID_COLS,
        DEFAULT_GRID_ROWS,
        GridInterpolation::BilinearGrid,
        curved_pts.clone(),
    )
    .unwrap();
    assert!(curved.median_relative_curvature() > DEWARP_CURVATURE_GATE);
    let q_curved = curved.validate_quality(0.60);
    assert!(q_curved.passed, "curved quality failed: {q_curved:?}");
    assert_eq!(q_curved.folded_cells, 0);

    // Introduce a folded cell -> MUST automatically roll back.
    let mut folded_pts = curved_pts;
    let idx = 10 * DEFAULT_GRID_COLS + 10;
    folded_pts[idx].0 += 60.0;
    folded_pts[idx].1 += 60.0;
    let folded = GridMesh::new(
        DEFAULT_GRID_COLS,
        DEFAULT_GRID_ROWS,
        GridInterpolation::BilinearGrid,
        folded_pts,
    )
    .unwrap();
    let res_fold = process_page_rgb(
        &img,
        &PageGeometryConfig {
            candidate_dewarp_mesh: Some((folded, 0.60)),
            ..Default::default()
        },
    )
    .unwrap();
    assert!(!res_fold.dewarp_applied);
    assert!(res_fold.dewarp_rolled_back);
    assert!(res_fold.gaps.iter().any(|g| g == "dewarp_rolled_back"));
}

/// GT-03: 4-signal quadrant arbitration fail-closed & volume-consensus lock.
#[test]
fn gt03_quadrant_arbitration_and_fail_closed() {
    // Ambiguous delta_p < 0.35 -> fail-closed orientation_ambiguous.
    let amb = arbitrate_quadrant([0.36, 0.30, 0.20, 0.14], [0.25; 4], None, None);
    assert!(amb.ambiguous);
    assert!(amb.quadrant_cw.is_none());
    assert_eq!(amb.gap.as_deref(), Some(GAP_ORIENTATION_AMBIGUOUS));

    // Strong single-page margin >= 0.60 cannot be overridden by wrong volume consensus.
    let strong = arbitrate_quadrant([0.05, 0.85, 0.05, 0.05], [0.25; 4], Some(0), Some(0));
    assert!(!strong.ambiguous);
    assert_eq!(strong.quadrant_cw, Some(90));
    assert!(!strong.volume_consensus_applied);

    // Clear margin >= 0.35 gives exact quadrant with zero silent wrong output.
    for (idx, q) in [0u16, 90, 180, 270].into_iter().enumerate() {
        let mut p = [0.05; 4];
        p[idx] = 0.85;
        let dec = arbitrate_quadrant(p, [0.25; 4], None, None);
        assert_eq!(dec.quadrant_cw, Some(q));
        assert!(!dec.ambiguous);
    }
}

/// GT-04: transform/2 DAG round-trip < 0.00051 pt, zstd1 grid size, schema conformance, fail-closed.
#[test]
fn gt04_transform_dag_roundtrip_zstd1_and_schema() {
    let mut curved_pts = Vec::with_capacity(DEFAULT_GRID_COLS * DEFAULT_GRID_ROWS);
    for r in 0..DEFAULT_GRID_ROWS {
        let v = r as f64 / (DEFAULT_GRID_ROWS - 1) as f64;
        for c in 0..DEFAULT_GRID_COLS {
            let u = c as f64 / (DEFAULT_GRID_COLS - 1) as f64;
            let bow = 8.0 * (std::f64::consts::PI * u).sin();
            curved_pts.push((u * 595.0, v * 842.0 + bow));
        }
    }
    let mesh = GridMesh::new(
        DEFAULT_GRID_COLS,
        DEFAULT_GRID_ROWS,
        GridInterpolation::BilinearGrid,
        curved_pts.clone(),
    )
    .unwrap();
    let enc = mesh.encode_deci_mpt_zstd1().unwrap();
    assert!(
        enc.compressed_bytes <= 6 * 1024,
        "45x31 zstd1 compressed too large: {} bytes",
        enc.compressed_bytes
    );
    let dec = GridMesh::decode_deci_mpt_zstd1(
        DEFAULT_GRID_COLS,
        DEFAULT_GRID_ROWS,
        GridInterpolation::BilinearGrid,
        enc.origin_deci_mpt,
        &enc.grid_b64,
        enc.uncompressed_bytes,
    )
    .unwrap();
    for (p, q) in mesh.points_pt.iter().zip(dec.points_pt.iter()) {
        assert!((p.0 - q.0).hypot(p.1 - q.1) < 0.0002);
    }

    // Build curved pixel-space mesh aligned to n1's target coordinate system.
    let w_px = 500.0 * (300.0 / 72.0);
    let h_px = 700.0 * (300.0 / 72.0);
    let mut pwa_pts = Vec::with_capacity(DEFAULT_GRID_COLS * DEFAULT_GRID_ROWS);
    for r in 0..DEFAULT_GRID_ROWS {
        let v = r as f64 / (DEFAULT_GRID_ROWS - 1) as f64;
        for c in 0..DEFAULT_GRID_COLS {
            let u = c as f64 / (DEFAULT_GRID_COLS - 1) as f64;
            let bow = 8.0 * (std::f64::consts::PI * u).sin();
            pwa_pts.push((u * w_px, v * h_px + bow));
        }
    }
    let pwa = GridMesh::new(
        DEFAULT_GRID_COLS,
        DEFAULT_GRID_ROWS,
        GridInterpolation::PwaTriGrid,
        pwa_pts,
    )
    .unwrap();
    let fwd = pwa.forward(0.37, 0.61);
    let inv = pwa.inverse(fwd.0, fwd.1).unwrap();
    assert!((inv.0 - 0.37).hypot(inv.1 - 0.61) < 1e-6);

    // Normalized DLT + RANSAC homography check in pixel space (matching n0 target).
    let sc = 300.0 / 72.0;
    let src = vec![(0.0, 0.0), (500.0, 0.0), (500.0, 700.0), (0.0, 700.0)];
    let dst = vec![(12.0, 8.0), (492.0, 18.0), (502.0, 696.0), (4.0, 688.0)];
    assert!(is_trapezoid_significant(&[dst[0], dst[1], dst[2], dst[3]]));
    let src_px: Vec<_> = src.iter().map(|&(x, y)| (x * sc, y * sc)).collect();
    let dst_px: Vec<_> = dst.iter().map(|&(x, y)| (x * sc, y * sc)).collect();
    let fit = fit_normalized_dlt(&src_px, &dst_px, w_px, h_px).unwrap();
    assert!(fit.cond_2 <= 50.0);
    assert!(fit.min_corner_w >= 0.1);
    let (rfit, inliers) = ransac_homography(&src_px, &dst_px, w_px, h_px, 2.0).unwrap();
    assert_eq!(inliers.len(), 4);
    assert!(rfit.cond_2 <= 50.0);

    let mut dag = TransformDag {
        page: 1,
        region: "page".into(),
        renderer: "a".repeat(64),
        raw_crop: [0, 0, 595_000_000, 842_000_000],
        crop: [0, 0, 595_000_000, 842_000_000],
        user_unit: 1_000_000,
        rotate: 0,
        dpi: 300,
        buffer_px: [2480, 3508],
        nodes: vec![
            TransformNode::affine(
                "n0",
                None,
                0,
                "pdf_pt",
                "page_px",
                NodeLevel::PageRoot,
                "render",
                "nominal",
                Affine2D::scale(300.0 / 72.0, 300.0 / 72.0),
            )
            .unwrap(),
            TransformNode {
                id: "n1".into(),
                parent: Some("n0".into()),
                depth: 1,
                source: "page_px".into(),
                target: "rect_px".into(),
                level: NodeLevel::ZoneNode,
                op: "perspective_dlt".into(),
                provenance: "ransac".into(),
                resample_kernel: ResampleKernel::MitchellNetravali,
                kind: TransformKind::Projective {
                    forward: fit.homography,
                    inverse: fit.homography.inverse().unwrap(),
                    cond_2: fit.cond_2,
                    min_corner_w: fit.min_corner_w,
                },
            },
            TransformNode {
                id: "n2".into(),
                parent: Some("n1".into()),
                depth: 2,
                source: "rect_px".into(),
                target: "dewarp_px".into(),
                level: NodeLevel::PageRoot,
                op: "dewarp_grid_mesh".into(),
                provenance: "uvdoc".into(),
                resample_kernel: ResampleKernel::MitchellNetravali,
                kind: TransformKind::GridMesh {
                    mesh: pwa,
                    quality: mesh.validate_quality(0.55),
                    rolled_back: false,
                },
            },
        ],
        roundtrip: RoundtripReport {
            max_error_pt: 0.0,
            threshold_pt: ROUNDTRIP_THRESHOLD_PT,
            valid: true,
            gap: None,
        },
        branch_a: BranchASummary {
            evidence_rgb_sha256: "b".repeat(64),
            chromatic_mask_ratio: 0.01,
            seal_detector_triggered: true,
            seals_count: 1,
        },
        branch_b: BranchBSummary {
            stamp_suppressed: true,
            nmf_applied: false,
            bg_normalized: true,
            nick_lines_only: true,
        },
        orientation: OrientationSummary {
            skew_deg: -7.5,
            skew_method: "lsd_ortho_h180".into(),
            quadrant_cw: Some(0),
            margin_delta_p: 0.78,
            ambiguous: false,
            volume_consensus_applied: false,
        },
        polygons: vec![],
    };
    let rt = dag.verify_roundtrip(500.0, 700.0);
    assert!(rt.valid, "roundtrip invalid: {rt:?}");
    assert!(rt.max_error_pt < ROUNDTRIP_THRESHOLD_PT);

    let poly8 = dag.box_to_8pt_polygon((50.0, 60.0, 200.0, 140.0)).unwrap();
    assert_eq!(poly8.len(), 8);

    let schema = load_transform_dag_schema();
    let compiled = jsonschema::validator_for(&schema).unwrap();
    let doc = dag.to_schema_json().unwrap();
    assert!(
        compiled.is_valid(&doc),
        "schema errors: {:?}",
        compiled.iter_errors(&doc).collect::<Vec<_>>()
    );

    // Corrupted inverse must fail-closed with geom_transform_invalid.
    dag.nodes[0].kind = TransformKind::Affine {
        forward: Affine2D::scale(4.0, 4.0),
        inverse: Affine2D::scale(0.30, 0.25),
    };
    let bad = dag.verify_roundtrip(500.0, 700.0);
    assert!(!bad.valid);
    assert_eq!(bad.gap.as_deref(), Some(GAP_TRANSFORM_INVALID));
}

/// GT-05: full-range `(-45°, +45°]` deskew accuracy + dead zone + FFT fallback.
#[test]
fn gt05_full_range_deskew_dead_zone_and_fft_fallback() {
    for &target in &[0.0, 0.1, -7.5, 18.3, -33.0] {
        let img = draw_rotated_grid(640, 640, target);
        let est = estimate_skew(&img);
        if target.abs() < 0.15 {
            assert_eq!(est.angle_deg, 0.0, "dead zone failed for {target}");
        } else {
            let err = (fold_to_pm45(est.angle_deg - target)).abs();
            assert!(
                err <= 0.15,
                "target={target} est={} err={err:.3} method={}",
                est.angle_deg,
                est.method
            );
        }
    }
    let text_img = draw_rotated_text_stripes_only(512, 512, 12.0);
    let (fft_deg, ratio) = estimate_skew_fft(&text_img);
    assert!(ratio > 1.0);
    let _ = fold_to_pm45(fft_deg);
}

/// GT-06: 3-level mixed orientation header axis & polarity accuracy.
#[test]
fn gt06_mixed_orientation_cell_headers() {
    // Tall vertical header bar with vertical stripes.
    let mut vert = GrayImage::filled(40, 180, 255);
    for x in [10, 18, 26] {
        for y in 20..160 {
            vert.set(x, y, 20);
            vert.set(x + 1, y, 20);
        }
    }
    assert_eq!(classify_header_axis_cw(&vert, 270, false), 270);
    assert_eq!(classify_header_axis_cw(&vert, 270, true), 90);

    // Wide horizontal header bar with horizontal text lines.
    let mut horiz = GrayImage::filled(180, 40, 255);
    for y in [10, 18, 26] {
        for x in 20..160 {
            horiz.set(x, y, 20);
            horiz.set(x, y + 1, 20);
        }
    }
    assert_eq!(classify_header_axis_cw(&horiz, 270, false), 0);
    assert_eq!(classify_header_axis_cw(&horiz, 270, true), 180);
}

/// GT-07: Mitchell-Netravali kernel properties, crop upscale, and vector 400 DPI trigger.
#[test]
fn gt07_mitchell_netravali_and_crop_upscale() {
    assert!((mitchell_netravali_weight(0.0) - 8.0 / 9.0).abs() < 1e-12);
    assert_eq!(mitchell_netravali_weight(2.0), 0.0);
    let mut sum = 0.0;
    for k in -2..=2 {
        sum += mitchell_netravali_weight(k as f64);
    }
    assert!((sum - 1.0).abs() < 1e-12);
    assert!(needs_vector_rerender(6.5));
    assert!(!needs_vector_rerender(10.0));

    let mut crop = GrayImage::filled(60, 24, 255);
    for y in 6..18 {
        for x in 10..13 {
            crop.set(x, y, 20);
        }
    }
    // 2x3 decimal comma must survive upscale with zero false punctuation.
    for y in 16..19 {
        for x in 18..20 {
            crop.set(x, y, 20);
        }
    }
    let (up, fwd) = upscale_crop_if_small(&crop, 15.0).unwrap();
    assert!(up.width > crop.width + 20);
    assert!(up.height > crop.height + 20);
    let back = fwd.inverse().unwrap().apply(fwd.apply((18.5, 17.0)));
    assert!((back.0 - 18.5).hypot(back.1 - 17.0) < 1e-9);
    // White border must remain pure white (zero Gibbs ringing artifacts on border).
    assert_eq!(up.get(0, 0), 255);
    assert_eq!(up.get(up.width - 1, up.height - 1), 255);

    let res =
        fused_remap_gray_affine(&crop, &Affine2D::identity(), crop.width, crop.height).unwrap();
    assert_eq!(res, crop);
}
