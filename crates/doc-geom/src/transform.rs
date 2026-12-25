//! Reversible `transform/2` DAG matching `schemas/v1/transform-dag.json`.

use crate::grid::{GRID_ENCODING, GridInterpolation, GridMesh, GridQuality};
use crate::linalg::{Affine2D, Homography3x3, format_decimal_canonical};
use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};

pub const MAX_DAG_DEPTH: u8 = 4;
pub const ROUNDTRIP_THRESHOLD_PT: f64 = 0.00051;
pub const GAP_TRANSFORM_INVALID: &str = "geom_transform_invalid";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum NodeLevel {
    PageRoot,
    ZoneNode,
    CellHeaderNode,
    CropNode,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ResampleKernel {
    #[serde(rename = "mitchell_netravali_b1_3_c1_3")]
    MitchellNetravali,
    BoxArea,
    None,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RoundtripReport {
    pub max_error_pt: f64,
    pub threshold_pt: f64,
    pub valid: bool,
    pub gap: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BranchASummary {
    pub evidence_rgb_sha256: String,
    pub chromatic_mask_ratio: f64,
    pub seal_detector_triggered: bool,
    pub seals_count: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BranchBSummary {
    pub stamp_suppressed: bool,
    pub nmf_applied: bool,
    pub bg_normalized: bool,
    pub nick_lines_only: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OrientationSummary {
    pub skew_deg: f64,
    pub skew_method: String,
    pub quadrant_cw: Option<u16>,
    pub margin_delta_p: f64,
    pub ambiguous: bool,
    pub volume_consensus_applied: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct PointI64 {
    pub x: i64,
    pub y: i64,
}

#[derive(Debug, Clone)]
pub enum TransformKind {
    Affine {
        forward: Affine2D,
        inverse: Affine2D,
    },
    Projective {
        forward: Homography3x3,
        inverse: Homography3x3,
        cond_2: f64,
        min_corner_w: f64,
    },
    GridMesh {
        mesh: GridMesh,
        quality: GridQuality,
        rolled_back: bool,
    },
}

#[derive(Debug, Clone)]
pub struct TransformNode {
    pub id: String,
    pub parent: Option<String>,
    pub depth: u8,
    pub source: String,
    pub target: String,
    pub level: NodeLevel,
    pub op: String,
    pub provenance: String,
    pub resample_kernel: ResampleKernel,
    pub kind: TransformKind,
}

impl TransformNode {
    #[allow(clippy::too_many_arguments)]
    pub fn affine(
        id: impl Into<String>,
        parent: Option<String>,
        depth: u8,
        source: impl Into<String>,
        target: impl Into<String>,
        level: NodeLevel,
        op: impl Into<String>,
        provenance: impl Into<String>,
        forward: Affine2D,
    ) -> Result<Self> {
        ensure!(depth <= MAX_DAG_DEPTH, "dag_depth_exceeded");
        let inverse = forward.inverse()?;
        Ok(Self {
            id: id.into(),
            parent,
            depth,
            source: source.into(),
            target: target.into(),
            level,
            op: op.into(),
            provenance: provenance.into(),
            resample_kernel: ResampleKernel::MitchellNetravali,
            kind: TransformKind::Affine { forward, inverse },
        })
    }

    pub fn forward_pt(&self, p: (f64, f64)) -> Result<(f64, f64)> {
        match &self.kind {
            TransformKind::Affine { forward, .. } => Ok(forward.apply(p)),
            TransformKind::Projective { forward, .. } => forward.apply(p),
            TransformKind::GridMesh {
                mesh, rolled_back, ..
            } => {
                if *rolled_back {
                    return Ok(p);
                }
                let max_x = mesh.points_pt.iter().map(|q| q.0).fold(0.0f64, f64::max);
                let max_y = mesh.points_pt.iter().map(|q| q.1).fold(0.0f64, f64::max);
                let (u, v) = mesh.inverse(p.0, p.1)?;
                Ok((u * max_x, v * max_y))
            }
        }
    }

    pub fn inverse_pt(&self, p: (f64, f64)) -> Result<(f64, f64)> {
        match &self.kind {
            TransformKind::Affine { inverse, .. } => Ok(inverse.apply(p)),
            TransformKind::Projective { inverse, .. } => inverse.apply(p),
            TransformKind::GridMesh {
                mesh, rolled_back, ..
            } => {
                if *rolled_back {
                    return Ok(p);
                }
                let max_x = mesh.points_pt.iter().map(|q| q.0).fold(1.0f64, f64::max);
                let max_y = mesh.points_pt.iter().map(|q| q.1).fold(1.0f64, f64::max);
                Ok(mesh.forward(p.0 / max_x, p.1 / max_y))
            }
        }
    }
}

#[derive(Debug, Clone)]
pub struct TransformDag {
    pub page: u64,
    pub region: String,
    pub renderer: String,
    pub raw_crop: [i64; 4],
    pub crop: [i64; 4],
    pub user_unit: i64,
    pub rotate: u16,
    pub dpi: i64,
    pub buffer_px: [i64; 2],
    pub nodes: Vec<TransformNode>,
    pub roundtrip: RoundtripReport,
    pub branch_a: BranchASummary,
    pub branch_b: BranchBSummary,
    pub orientation: OrientationSummary,
    pub polygons: Vec<Vec<PointI64>>,
}

impl TransformDag {
    pub fn push_node(&mut self, node: TransformNode) -> Result<()> {
        ensure!(node.depth <= MAX_DAG_DEPTH, "dag_depth_exceeded");
        ensure!(self.nodes.len() < 16, "dag_node_limit");
        self.nodes.push(node);
        Ok(())
    }

    pub fn forward_chain(&self, mut p: (f64, f64)) -> Result<(f64, f64)> {
        for node in &self.nodes {
            p = node.forward_pt(p)?;
        }
        Ok(p)
    }

    pub fn inverse_chain(&self, mut p: (f64, f64)) -> Result<(f64, f64)> {
        for node in self.nodes.iter().rev() {
            p = node.inverse_pt(p)?;
        }
        Ok(p)
    }

    /// Collapse pure-affine DAG into a single `Affine2D` for fast incremental remap.
    pub fn collapsed_affine(&self) -> Option<Affine2D> {
        let mut acc = Affine2D::identity();
        for node in &self.nodes {
            match &node.kind {
                TransformKind::Affine { forward, .. } => acc = forward.then(&acc),
                _ => return None,
            }
        }
        Some(acc)
    }

    /// Map a 3..64 vertex polygon through the forward chain.
    pub fn map_polygon_forward(&self, pts: &[(f64, f64)]) -> Result<Vec<(f64, f64)>> {
        ensure!((3..=64).contains(&pts.len()), "polygon_vertex_count");
        pts.iter().map(|&p| self.forward_chain(p)).collect()
    }

    /// Lift a 4-corner box into an 8-point polygon (corners + edge midpoints) in target space.
    pub fn box_to_8pt_polygon(&self, rect: (f64, f64, f64, f64)) -> Result<Vec<(f64, f64)>> {
        let (x0, y0, x1, y1) = rect;
        let mx = 0.5 * (x0 + x1);
        let my = 0.5 * (y0 + y1);
        let ring = [
            (x0, y0),
            (mx, y0),
            (x1, y0),
            (x1, my),
            (x1, y1),
            (mx, y1),
            (x0, y1),
            (x0, my),
        ];
        self.map_polygon_forward(&ring)
    }

    /// Verify forward->inverse roundtrip error in PDF points (`< 0.00051 pt`).
    pub fn verify_roundtrip(&mut self, width_pt: f64, height_pt: f64) -> RoundtripReport {
        let mut max_err = 0.0f64;
        let mut failed = false;
        let samples = 5usize;
        for iy in 0..=samples {
            let fy = 0.05 + 0.90 * (iy as f64 / samples as f64);
            for ix in 0..=samples {
                let fx = 0.05 + 0.90 * (ix as f64 / samples as f64);
                let orig = (fx * width_pt, fy * height_pt);
                let Ok(fwd) = self.forward_chain(orig) else {
                    failed = true;
                    max_err = f64::INFINITY;
                    break;
                };
                let Ok(back) = self.inverse_chain(fwd) else {
                    failed = true;
                    max_err = f64::INFINITY;
                    break;
                };
                let err = (back.0 - orig.0).hypot(back.1 - orig.1);
                if !err.is_finite() {
                    failed = true;
                    max_err = f64::INFINITY;
                    break;
                }
                max_err = max_err.max(err);
            }
        }
        let valid = !failed && max_err < ROUNDTRIP_THRESHOLD_PT;
        let report = RoundtripReport {
            max_error_pt: if max_err.is_finite() { max_err } else { 999.0 },
            threshold_pt: ROUNDTRIP_THRESHOLD_PT,
            valid,
            gap: if valid {
                None
            } else {
                Some(GAP_TRANSFORM_INVALID.to_string())
            },
        };
        self.roundtrip = report.clone();
        report
    }

    /// Serialize to JSON conforming to `schemas/v1/transform-dag.json`.
    pub fn to_schema_json(&self) -> Result<serde_json::Value> {
        let max_depth = self
            .nodes
            .iter()
            .map(|n| n.depth)
            .max()
            .unwrap_or(0)
            .clamp(1, MAX_DAG_DEPTH);
        let mut nodes_json = Vec::with_capacity(self.nodes.len());
        for node in &self.nodes {
            let mut obj = serde_json::Map::new();
            obj.insert("id".into(), serde_json::json!(node.id));
            obj.insert("parent".into(), serde_json::json!(node.parent));
            obj.insert("depth".into(), serde_json::json!(node.depth));
            obj.insert("source".into(), serde_json::json!(node.source));
            obj.insert("target".into(), serde_json::json!(node.target));
            obj.insert("level".into(), serde_json::to_value(node.level)?);
            obj.insert("op".into(), serde_json::json!(node.op));
            obj.insert("provenance".into(), serde_json::json!(node.provenance));
            obj.insert(
                "resample_kernel".into(),
                serde_json::to_value(node.resample_kernel)?,
            );
            match &node.kind {
                TransformKind::Affine { forward, inverse } => {
                    obj.insert("kind".into(), serde_json::json!("affine"));
                    obj.insert("forward".into(), serde_json::json!(forward.to_decimals()));
                    obj.insert("inverse".into(), serde_json::json!(inverse.to_decimals()));
                }
                TransformKind::Projective {
                    forward,
                    inverse,
                    cond_2,
                    min_corner_w,
                } => {
                    obj.insert("kind".into(), serde_json::json!("projective"));
                    obj.insert("forward".into(), serde_json::json!(forward.to_decimals()));
                    obj.insert("inverse".into(), serde_json::json!(inverse.to_decimals()));
                    obj.insert("cond_2".into(), serde_json::json!(cond_2));
                    obj.insert("min_corner_w".into(), serde_json::json!(min_corner_w));
                }
                TransformKind::GridMesh {
                    mesh,
                    quality,
                    rolled_back,
                } => {
                    let enc = mesh.encode_deci_mpt_zstd1()?;
                    obj.insert("kind".into(), serde_json::json!("grid_mesh"));
                    obj.insert("cols".into(), serde_json::json!(mesh.cols));
                    obj.insert("rows".into(), serde_json::json!(mesh.rows));
                    obj.insert(
                        "interpolation".into(),
                        serde_json::to_value(mesh.interpolation)?,
                    );
                    obj.insert("encoding".into(), serde_json::json!(GRID_ENCODING));
                    obj.insert(
                        "origin_deci_mpt".into(),
                        serde_json::json!(enc.origin_deci_mpt),
                    );
                    obj.insert("grid_b64".into(), serde_json::json!(enc.grid_b64));
                    obj.insert(
                        "uncompressed_bytes".into(),
                        serde_json::json!(enc.uncompressed_bytes),
                    );
                    obj.insert(
                        "compressed_bytes".into(),
                        serde_json::json!(enc.compressed_bytes),
                    );
                    obj.insert("quality".into(), serde_json::to_value(quality)?);
                    obj.insert("rolled_back".into(), serde_json::json!(rolled_back));
                }
            }
            nodes_json.push(serde_json::Value::Object(obj));
        }
        let mut root = serde_json::json!({
            "schema": "transform/2",
            "v": 2,
            "page": self.page,
            "region": self.region,
            "renderer": self.renderer,
            "raw_crop": self.raw_crop,
            "crop": self.crop,
            "user_unit": self.user_unit,
            "rotate": self.rotate,
            "dpi": self.dpi,
            "scale": "UserUnit*DPI/72",
            "buffer_px": self.buffer_px,
            "rounding": "half-open-outward",
            "max_depth": max_depth,
            "nodes": nodes_json,
            "roundtrip": self.roundtrip,
            "branch_a": self.branch_a,
            "branch_b": self.branch_b,
            "orientation": self.orientation,
        });
        if !self.polygons.is_empty() {
            root["polygons"] = serde_json::to_value(&self.polygons)?;
        }
        let _ = (
            format_decimal_canonical(0.0),
            GridInterpolation::BilinearGrid,
        );
        Ok(root)
    }
}
