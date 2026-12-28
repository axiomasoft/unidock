"""Reversible `transform/2` DAG, normalized DLT homography, `grid_mesh`, and round-trip guard."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from adapters.ocr.geometry.grid_mesh import (
    GRID_ENCODING,
    GridMesh,
    GridQuality,
)

ROOT = Path(__file__).resolve().parents[3]
TRANSFORM_DAG_SCHEMA = Draft202012Validator(
    json.loads((ROOT / "schemas/v1/transform-dag.json").read_text(encoding="utf-8"))
)

MAX_DAG_DEPTH = 4
ROUNDTRIP_THRESHOLD_PT = 0.00051
GAP_TRANSFORM_INVALID = "geom_transform_invalid"
HOMOGRAPHY_COND2_MAX = 50.0
HOMOGRAPHY_MIN_CORNER_W = 0.1
TRAPEZOID_ANGLE_DIFF_DEG = 1.2


def _fmt_dec(val: float) -> str:
    if not math.isfinite(val) or abs(val) < 1e-12:
        return "0"
    s = format(Decimal(f"{val:.12f}").normalize(), "f")
    return "0" if s in ("", "-0") else s


@dataclass(frozen=True)
class Affine2D:
    m: tuple[float, float, float, float, float, float]

    @classmethod
    def identity(cls) -> Affine2D:
        return cls((1.0, 0.0, 0.0, 1.0, 0.0, 0.0))

    @classmethod
    def scale(cls, sx: float, sy: float) -> Affine2D:
        return cls((sx, 0.0, 0.0, sy, 0.0, 0.0))

    @classmethod
    def translate(cls, tx: float, ty: float) -> Affine2D:
        return cls((1.0, 0.0, 0.0, 1.0, tx, ty))

    @classmethod
    def rotate_center(
        cls,
        angle_cw_deg: float,
        before: tuple[float, float],
        after: tuple[float, float],
    ) -> Affine2D:
        rad = math.radians(angle_cw_deg)
        c, s = math.cos(rad), math.sin(rad)
        c = 0.0 if abs(c) <= 1e-14 else c
        s = 0.0 if abs(s) <= 1e-14 else s
        return (
            cls.translate(after[0] * 0.5, after[1] * 0.5)
            .then(cls((c, s, -s, c, 0.0, 0.0)))
            .then(cls.translate(-before[0] * 0.5, -before[1] * 0.5))
        )

    def then(self, other: Affine2D) -> Affine2D:
        g, h, i, j, k, ty = self.m
        a, b, c, d, e, f = other.m
        return Affine2D(
            (
                g * a + i * b,
                h * a + j * b,
                g * c + i * d,
                h * c + j * d,
                g * e + i * f + k,
                h * e + j * f + ty,
            )
        )

    def apply(self, pt: tuple[float, float]) -> tuple[float, float]:
        a, b, c, d, e, f = self.m
        return a * pt[0] + c * pt[1] + e, b * pt[0] + d * pt[1] + f

    def inverse(self) -> Affine2D:
        a, b, c, d, e, f = self.m
        det = a * d - b * c
        if not all(math.isfinite(x) for x in self.m) or abs(det) <= 1e-14:
            raise ValueError("singular_affine")
        return Affine2D(
            (
                d / det,
                -b / det,
                -c / det,
                a / det,
                (c * f - d * e) / det,
                (b * e - a * f) / det,
            )
        )

    def to_decimals(self) -> list[str]:
        return [_fmt_dec(x) for x in self.m]


def _jacobi_eigen_sym(mat: list[list[float]], max_iter: int = 200) -> tuple[list[float], list[list[float]]]:
    n = len(mat)
    a = [row[:] for row in mat]
    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    for _ in range(max_iter):
        p, q, max_off = 0, 1, 0.0
        for i in range(n):
            for j in range(i + 1, n):
                if abs(a[i][j]) > max_off:
                    max_off = abs(a[i][j])
                    p, q = i, j
        if max_off < 1e-14:
            break
        app, aqq, apq = a[p][p], a[q][q], a[p][q]
        tau = (aqq - app) / (2.0 * apq)
        t = (1.0 / (tau + math.hypot(1.0, tau))) if tau >= 0.0 else (-1.0 / (-tau + math.hypot(1.0, tau)))
        c = 1.0 / math.hypot(1.0, t)
        s = t * c
        for k in range(n):
            if k != p and k != q:
                akp, akq = a[k][p], a[k][q]
                a[k][p] = a[p][k] = c * akp - s * akq
                a[k][q] = a[q][k] = s * akp + c * akq
        a[p][p] = c * c * app - 2.0 * s * c * apq + s * s * aqq
        a[q][q] = s * s * app + 2.0 * s * c * apq + c * c * aqq
        a[p][q] = a[q][p] = 0.0
        for k in range(n):
            vkp, vkq = v[k][p], v[k][q]
            v[k][p] = c * vkp - s * vkq
            v[k][q] = s * vkp + c * vkq
    return [a[i][i] for i in range(n)], v


@dataclass(frozen=True)
class Homography3x3:
    h: tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]

    def apply_w(self, pt: tuple[float, float]) -> tuple[float, float, float]:
        x, y = pt
        h = self.h
        return (
            h[0][0] * x + h[0][1] * y + h[0][2],
            h[1][0] * x + h[1][1] * y + h[1][2],
            h[2][0] * x + h[2][1] * y + h[2][2],
        )

    def apply(self, pt: tuple[float, float]) -> tuple[float, float]:
        x, y, w = self.apply_w(pt)
        if not math.isfinite(w) or abs(w) <= 1e-12:
            raise ValueError("projective_horizon")
        return x / w, y / w

    def mul(self, rhs: Homography3x3) -> Homography3x3:
        out = tuple(tuple(sum(self.h[r][k] * rhs.h[k][c] for k in range(3)) for c in range(3)) for r in range(3))
        return Homography3x3(out)  # type: ignore[arg-type]

    def inverse(self) -> Homography3x3:
        m = self.h
        c00 = m[1][1] * m[2][2] - m[1][2] * m[2][1]
        c01 = -(m[1][0] * m[2][2] - m[1][2] * m[2][0])
        c02 = m[1][0] * m[2][1] - m[1][1] * m[2][0]
        det = m[0][0] * c00 + m[0][1] * c01 + m[0][2] * c02
        if not math.isfinite(det) or abs(det) <= 1e-14:
            raise ValueError("singular_homography")
        inv = 1.0 / det
        return Homography3x3(
            (
                (
                    c00 * inv,
                    -(m[0][1] * m[2][2] - m[0][2] * m[2][1]) * inv,
                    (m[0][1] * m[1][2] - m[0][2] * m[1][1]) * inv,
                ),
                (
                    c01 * inv,
                    (m[0][0] * m[2][2] - m[0][2] * m[2][0]) * inv,
                    -(m[0][0] * m[1][2] - m[0][2] * m[1][0]) * inv,
                ),
                (
                    c02 * inv,
                    -(m[0][0] * m[2][1] - m[0][1] * m[2][0]) * inv,
                    (m[0][0] * m[1][1] - m[0][1] * m[1][0]) * inv,
                ),
            )
        )

    def condition_number(self) -> float:
        ata = [[sum(self.h[k][r] * self.h[k][c] for k in range(3)) for c in range(3)] for r in range(3)]
        evals, _ = _jacobi_eigen_sym(ata, max_iter=64)
        hi = max(max(evals), 0.0)
        lo = min(evals)
        return math.inf if lo <= 1e-18 else math.sqrt(hi / lo)

    def min_corner_w(self, width: float, height: float) -> float:
        return min(self.apply_w(p)[2] for p in ((0.0, 0.0), (width, 0.0), (width, height), (0.0, height)))

    def to_decimals(self) -> list[str]:
        return [_fmt_dec(v) for row in self.h for v in row]


def is_trapezoid_significant(quad: list[tuple[float, float]]) -> bool:
    if len(quad) != 4:
        return False
    tl, tr, br, bl = quad

    def _diff(a: float, b: float) -> float:
        d = (a - b) % 360.0
        return min(d, 360.0 - d)

    at = math.degrees(math.atan2(tr[1] - tl[1], tr[0] - tl[0]))
    ab = math.degrees(math.atan2(br[1] - bl[1], br[0] - bl[0]))
    al = math.degrees(math.atan2(bl[1] - tl[1], bl[0] - tl[0]))
    ar = math.degrees(math.atan2(br[1] - tr[1], br[0] - tr[0]))
    return _diff(al, ar) > TRAPEZOID_ANGLE_DIFF_DEG or _diff(at, ab) > TRAPEZOID_ANGLE_DIFF_DEG


def fit_normalized_dlt(
    src: list[tuple[float, float]],
    dst: list[tuple[float, float]],
    width: float,
    height: float,
) -> tuple[Homography3x3, float, float]:
    if len(src) < 4 or len(src) != len(dst) or width <= 0 or height <= 0:
        raise ValueError("invalid_dlt_inputs")
    sx, sy = 1.0 / width, 1.0 / height
    ata = [[0.0] * 9 for _ in range(9)]
    for (x, y), (u, v) in zip(src, dst, strict=False):
        xn, yn, un, vn = x * sx, y * sy, u * sx, v * sy
        for r in (
            (-xn, -yn, -1.0, 0.0, 0.0, 0.0, un * xn, un * yn, un),
            (0.0, 0.0, 0.0, -xn, -yn, -1.0, vn * xn, vn * yn, vn),
        ):
            for i in range(9):
                for j in range(9):
                    ata[i][j] += r[i] * r[j]
    evals, evecs = _jacobi_eigen_sym(ata)
    idx = min(range(9), key=lambda k: evals[k])
    vec = [evecs[k][idx] for k in range(9)]
    hn = Homography3x3(((vec[0], vec[1], vec[2]), (vec[3], vec[4], vec[5]), (vec[6], vec[7], vec[8])))
    if hn.apply_w((0.5, 0.5))[2] < 0.0:
        vec = [-x for x in vec]
    s = vec[8] if abs(vec[8]) > 1e-12 else 1.0
    vec = [x / s for x in vec]
    hn = Homography3x3(((vec[0], vec[1], vec[2]), (vec[3], vec[4], vec[5]), (vec[6], vec[7], vec[8])))
    cond_2 = hn.condition_number()
    min_w = hn.min_corner_w(1.0, 1.0)
    if not math.isfinite(cond_2) or cond_2 > HOMOGRAPHY_COND2_MAX or min_w < HOMOGRAPHY_MIN_CORNER_W:
        raise ValueError(f"homography_gate_rejected:cond2={cond_2:.2f},min_w={min_w:.3f}")
    t_norm = Homography3x3(((sx, 0.0, 0.0), (0.0, sy, 0.0), (0.0, 0.0, 1.0)))
    t_inv = Homography3x3(((width, 0.0, 0.0), (0.0, height, 0.0), (0.0, 0.0, 1.0)))
    return t_inv.mul(hn.mul(t_norm)), cond_2, min_w


@dataclass
class TransformNode:
    id: str
    parent: str | None
    depth: int
    source: str
    target: str
    level: str
    kind: str
    op: str
    provenance: str
    affine_fwd: Affine2D | None = None
    homography_fwd: Homography3x3 | None = None
    cond_2: float = 1.0
    min_corner_w: float = 1.0
    mesh: GridMesh | None = None
    quality: GridQuality | None = None
    rolled_back: bool = False
    resample_kernel: str = "mitchell_netravali_b1_3_c1_3"

    def forward(self, pt: tuple[float, float]) -> tuple[float, float]:
        if self.kind == "affine" and self.affine_fwd is not None:
            return self.affine_fwd.apply(pt)
        if self.kind == "projective" and self.homography_fwd is not None:
            return self.homography_fwd.apply(pt)
        if self.kind == "grid_mesh" and self.mesh is not None:
            return self.mesh.forward_point(pt)
        return pt

    def inverse(self, pt: tuple[float, float]) -> tuple[float, float]:
        if self.kind == "affine" and self.affine_fwd is not None:
            return self.affine_fwd.inverse().apply(pt)
        if self.kind == "projective" and self.homography_fwd is not None:
            return self.homography_fwd.inverse().apply(pt)
        if self.kind == "grid_mesh" and self.mesh is not None:
            return self.mesh.inverse_point(pt)
        return pt

    def to_dict(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "id": self.id,
            "parent": self.parent,
            "depth": self.depth,
            "source": self.source,
            "target": self.target,
            "level": self.level,
            "kind": self.kind,
            "op": self.op,
            "provenance": self.provenance,
            "resample_kernel": self.resample_kernel,
        }
        if self.kind == "affine" and self.affine_fwd is not None:
            base["forward"] = self.affine_fwd.to_decimals()
            base["inverse"] = self.affine_fwd.inverse().to_decimals()
        elif self.kind == "projective" and self.homography_fwd is not None:
            base["forward"] = self.homography_fwd.to_decimals()
            base["inverse"] = self.homography_fwd.inverse().to_decimals()
            base["cond_2"] = self.cond_2
            base["min_corner_w"] = self.min_corner_w
        elif self.kind == "grid_mesh" and self.mesh is not None and self.quality is not None:
            origin, b64, raw_len, cmp_len = self.mesh.encode_delta_b64()
            base.update(
                {
                    "cols": self.mesh.cols,
                    "rows": self.mesh.rows,
                    "interpolation": self.mesh.interpolation,
                    "encoding": GRID_ENCODING,
                    "origin_deci_mpt": origin,
                    "grid_b64": b64,
                    "uncompressed_bytes": raw_len,
                    "compressed_bytes": cmp_len,
                    "quality": self.quality.to_dict(),
                    "rolled_back": self.rolled_back,
                }
            )
        return base


@dataclass
class TransformDag:
    page: int
    region: str
    renderer: str
    raw_crop: list[int]
    crop: list[int]
    user_unit: int
    rotate: int
    dpi: int
    buffer_px: list[int]
    nodes: list[TransformNode] = field(default_factory=list)
    branch_a: dict[str, Any] = field(default_factory=dict)
    branch_b: dict[str, Any] = field(default_factory=dict)
    orientation: dict[str, Any] = field(default_factory=dict)
    polygons: list[list[dict[str, int]]] = field(default_factory=list)

    def add_node(self, node: TransformNode) -> None:
        if node.depth > MAX_DAG_DEPTH:
            raise ValueError("dag_depth_exceeded")
        self.nodes.append(node)

    def collapsed_affine(self) -> Affine2D | None:
        acc = Affine2D.identity()
        for node in self.nodes:
            if node.kind != "affine" or node.affine_fwd is None:
                return None
            acc = node.affine_fwd.then(acc)
        return acc

    def verify_roundtrip(self, width_pt: float, height_pt: float) -> dict[str, Any]:
        max_err = 0.0
        failed = False
        for iy in range(6):
            fy = 0.05 + 0.90 * (iy / 5.0)
            for ix in range(6):
                fx = 0.05 + 0.90 * (ix / 5.0)
                pt = (fx * width_pt, fy * height_pt)
                try:
                    cur = pt
                    for n in self.nodes:
                        cur = n.forward(cur)
                    for n in reversed(self.nodes):
                        cur = n.inverse(cur)
                    err = math.hypot(cur[0] - pt[0], cur[1] - pt[1])
                    if not math.isfinite(err):
                        failed = True
                        break
                    max_err = max(max_err, err)
                except Exception:
                    failed = True
                    break
        valid = not failed and max_err < ROUNDTRIP_THRESHOLD_PT
        return {
            "max_error_pt": max_err if math.isfinite(max_err) and not failed else 999.0,
            "threshold_pt": ROUNDTRIP_THRESHOLD_PT,
            "valid": valid,
            "gap": None if valid else GAP_TRANSFORM_INVALID,
        }

    def box_to_8pt_polygon(self, rect: tuple[float, float, float, float]) -> list[tuple[float, float]]:
        x0, y0, x1, y1 = rect
        mx, my = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        pts = [(x0, y0), (mx, y0), (x1, y0), (x1, my), (x1, y1), (mx, y1), (x0, y1), (x0, my)]
        out = []
        for p in pts:
            cur = p
            for n in self.nodes:
                cur = n.forward(cur)
            out.append(cur)
        return out

    def to_dict(self, width_pt: float, height_pt: float) -> dict[str, Any]:
        doc: dict[str, Any] = {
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
            "max_depth": max(1, min(MAX_DAG_DEPTH, max((n.depth for n in self.nodes), default=1))),
            "nodes": [n.to_dict() for n in self.nodes],
            "roundtrip": self.verify_roundtrip(width_pt, height_pt),
            "branch_a": self.branch_a,
            "branch_b": self.branch_b,
            "orientation": self.orientation,
        }
        if self.polygons:
            doc["polygons"] = self.polygons
        return doc


def validate_transform_dag(doc: dict[str, Any]) -> None:
    TRANSFORM_DAG_SCHEMA.validate(doc)
