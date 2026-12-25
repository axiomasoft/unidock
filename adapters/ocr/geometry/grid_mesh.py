"""Dewarp grid mesh (`45x31`), 4-corner Jacobian validation, and 2D-delta encoding."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import math
import struct
from typing import Any
import zlib

DEWARP_CURVATURE_GATE = 0.004
DET_RATIO_MIN = 0.35
DET_RATIO_MAX = 2.80
MAX_ANISOTROPY = 2.20
STRAIGHTNESS_RATIO_MAX = 0.75
GRID_ENCODING = "local_deci_mpt_i32_delta_zstd1"


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 == 1 else 0.5 * (s[mid - 1] + s[mid])


@dataclass(frozen=True)
class GridQuality:
    min_det_j: float
    min_det_ratio: float
    max_det_ratio: float
    max_anisotropy: float
    straightness_ratio: float
    folded_cells: int
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_det_j": self.min_det_j,
            "min_det_ratio": self.min_det_ratio,
            "max_det_ratio": self.max_det_ratio,
            "max_anisotropy": self.max_anisotropy,
            "straightness_ratio": self.straightness_ratio,
            "folded_cells": self.folded_cells,
            "passed": self.passed,
        }


@dataclass
class GridMesh:
    cols: int
    rows: int
    points_pt: list[tuple[float, float]]
    interpolation: str = "bilinear_grid"

    def at(self, r: int, c: int) -> tuple[float, float]:
        return self.points_pt[r * self.cols + c]

    @classmethod
    def flat(cls, cols: int, rows: int, width_pt: float, height_pt: float) -> GridMesh:
        pts = [
            ((c / (cols - 1)) * width_pt, (r / (rows - 1)) * height_pt)
            for r in range(rows)
            for c in range(cols)
        ]
        return cls(cols=cols, rows=rows, points_pt=pts)

    def median_relative_curvature(self) -> float:
        ratios: list[float] = []
        for r in range(self.rows):
            p0, p1 = self.at(r, 0), self.at(r, self.cols - 1)
            dx, dy = p1[0] - p0[0], p1[1] - p0[1]
            length = math.hypot(dx, dy)
            if length < 1e-6:
                continue
            dev = max(
                abs((self.at(r, c)[0] - p0[0]) * dy - (self.at(r, c)[1] - p0[1]) * dx) / length
                for c in range(1, self.cols - 1)
            )
            ratios.append(dev / length)
        return _median(ratios)

    def validate_quality(self, straightness_ratio: float) -> GridQuality:
        dets: list[float] = []
        max_aniso = 1.0
        min_det = math.inf
        folded = 0
        for r in range(self.rows - 1):
            for c in range(self.cols - 1):
                p00, p10 = self.at(r, c), self.at(r, c + 1)
                p11, p01 = self.at(r + 1, c + 1), self.at(r + 1, c)
                bad = False
                for s, t in ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)):
                    j00 = (1.0 - t) * (p10[0] - p00[0]) + t * (p11[0] - p01[0])
                    j10 = (1.0 - t) * (p10[1] - p00[1]) + t * (p11[1] - p01[1])
                    j01 = (1.0 - s) * (p01[0] - p00[0]) + s * (p11[0] - p10[0])
                    j11 = (1.0 - s) * (p01[1] - p00[1]) + s * (p11[1] - p10[1])
                    det = j00 * j11 - j01 * j10
                    dets.append(det)
                    min_det = min(min_det, det)
                    if det <= 0.0 or not math.isfinite(det):
                        bad = True
                    a = j00 * j00 + j10 * j10
                    b = j00 * j01 + j10 * j11
                    d = j01 * j01 + j11 * j11
                    disc = math.hypot(a - d, 2.0 * b)
                    s1 = math.sqrt(max(0.0, 0.5 * (a + d + disc)))
                    s2 = math.sqrt(max(0.0, 0.5 * (a + d - disc)))
                    max_aniso = max(max_aniso, s1 / s2 if s2 > 1e-12 else math.inf)
                if bad:
                    folded += 1
        med = _median(dets)
        min_r = (min(dets) / med) if med > 1e-12 else 0.0
        max_r = (max(dets) / med) if med > 1e-12 else math.inf
        passed = (
            folded == 0
            and min_det > 0.0
            and min_r >= DET_RATIO_MIN
            and max_r <= DET_RATIO_MAX
            and max_aniso <= MAX_ANISOTROPY
            and straightness_ratio <= STRAIGHTNESS_RATIO_MAX
        )
        return GridQuality(
            min_det_j=min_det,
            min_det_ratio=min_r,
            max_det_ratio=max_r,
            max_anisotropy=max_aniso,
            straightness_ratio=straightness_ratio,
            folded_cells=folded,
            passed=passed,
        )

    def encode_delta_b64(self) -> tuple[list[int], str, int, int]:
        """Encode control points as 2D-delta `local_deci_mpt_i32` (zlib fallback when zstd CLI absent)."""
        ox = round(self.points_pt[0][0] * 10_000.0)
        oy = round(self.points_pt[0][1] * 10_000.0)
        buf = bytearray()
        prev_row = [(0, 0)] * self.cols
        for r in range(self.rows):
            left = (0, 0)
            for c in range(self.cols):
                px, py = self.at(r, c)
                qx, qy = round(px * 10_000.0) - ox, round(py * 10_000.0) - oy
                if r == 0 and c == 0:
                    pr = (0, 0)
                elif r == 0:
                    pr = left
                elif c == 0:
                    pr = prev_row[c]
                else:
                    pr = (
                        prev_row[c][0] + left[0] - prev_row[c - 1][0],
                        prev_row[c][1] + left[1] - prev_row[c - 1][1],
                    )
                buf.extend(struct.pack("<ii", qx - pr[0], qy - pr[1]))
                left = (qx, qy)
                prev_row[c] = (qx, qy)
        packed = zlib.compress(bytes(buf), level=6)
        return [ox, oy], base64.b64encode(packed).decode("ascii"), len(buf), len(packed)
