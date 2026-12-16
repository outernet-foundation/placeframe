"""Rigid and similarity transforms, their robust fits, and pose errors.

A transform here is a `Sim3` = (scale, R, t) acting as x' = scale * R @ x + t, the same shape
scripts.icp_align and transform-reconstruction use. A pose is (R, c): the camera's rotation
world_from_camera and its centre in the world, both with OpenCV camera axes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 -- variable-length point sets, not worth shape-branding

Floats = NDArray[np.float64]
Sim3 = tuple[float, Floats, Floats]

IDENTITY: Sim3 = (1.0, np.eye(3), np.zeros(3))


def apply(transform: Sim3, points: Floats) -> Floats:
    s, rotation, t = transform
    return s * (points @ rotation.T) + t


def compose(outer: Sim3, inner: Sim3) -> Sim3:
    """`outer` after `inner`."""
    sa, ra, ta = outer
    sb, rb, tb = inner
    return sa * sb, ra @ rb, sa * (ra @ tb) + ta


def inverse(transform: Sim3) -> Sim3:
    s, rotation, t = transform
    return 1.0 / s, rotation.T, -(rotation.T @ t) / s


def transform_pose(transform: Sim3, rotation: Floats, centre: Floats) -> tuple[Floats, Floats]:
    """A camera pose (world_from_camera rotation, centre) carried into the transform's target frame."""
    s, r, t = transform
    return r @ rotation, s * (r @ centre) + t


def sim3_record(transform: Sim3) -> dict[str, Any]:
    s, rotation, t = transform
    return {"scale": float(s), "R": rotation.tolist(), "translation": t.tolist()}


def sim3_from_record(record: dict[str, Any]) -> Sim3:
    return (
        float(record.get("scale", 1.0)),
        np.asarray(record["R"], dtype=np.float64),
        np.asarray(record["translation"], dtype=np.float64),
    )


def rotation_angle_deg(rotation: Floats) -> float:
    cos = (float(np.trace(rotation)) - 1.0) / 2.0
    return float(np.degrees(np.arccos(np.clip(cos, -1.0, 1.0))))


def umeyama(src: Floats, dst: Floats, with_scale: bool, weights: Floats | None = None) -> Sim3:
    """Least-squares `dst ~ s R src + t` (Umeyama 1991), optionally weighted."""
    w = np.ones(len(src)) if weights is None else weights
    w = w / w.sum()
    mu_s = w @ src
    mu_d = w @ dst
    a = src - mu_s
    b = dst - mu_d
    cov = (b * w[:, None]).T @ a
    u, sig, vt = np.linalg.svd(cov)
    e = np.diag([1.0, 1.0, float(np.sign(np.linalg.det(u @ vt)))])
    rotation = u @ e @ vt
    var_s = float(w @ (a**2).sum(1))
    s = float(np.trace(np.diag(sig) @ e) / var_s) if with_scale else 1.0
    return s, rotation, mu_d - s * (rotation @ mu_s)


@dataclass(frozen=True)
class RobustFit:
    transform: Sim3
    inliers: NDArray[np.bool_]
    residuals: Floats  # per pair, in the destination frame's units

    def stats(self) -> dict[str, float]:
        inlier_residuals = self.residuals[self.inliers]
        return {
            "pairs": len(self.residuals),
            "inliers": int(self.inliers.sum()),
            "inlier_ratio": float(self.inliers.mean()) if len(self.inliers) else 0.0,
            "residual_median_m": float(np.median(inlier_residuals)) if len(inlier_residuals) else float("nan"),
            "residual_p90_m": float(np.percentile(inlier_residuals, 90)) if len(inlier_residuals) else float("nan"),
            "residual_rms_m": float(np.sqrt(np.mean(inlier_residuals**2))) if len(inlier_residuals) else float("nan"),
        }


def ransac_sim3(
    src: Floats,
    dst: Floats,
    threshold: float,
    with_scale: bool,
    iterations: int = 2000,
    seed: int = 0,
) -> RobustFit:
    """RANSAC over 3-point Umeyama samples, then a least-squares refit on the consensus."""
    if len(src) < 3:
        raise ValueError(f"need at least 3 pairs to fit a transform, got {len(src)}")
    rng = np.random.default_rng(seed)
    best: NDArray[np.bool_] = np.zeros(len(src), dtype=bool)
    best_cost = np.inf
    for _ in range(iterations):
        sample = rng.choice(len(src), 3, replace=False)
        a = src[sample]
        # a degenerate (near-collinear) sample fits nothing useful
        if np.linalg.norm(np.cross(a[1] - a[0], a[2] - a[0])) < 1e-6:
            continue
        candidate = umeyama(a, dst[sample], with_scale)
        if with_scale and not 1e-3 < candidate[0] < 1e3:
            continue
        residuals = np.linalg.norm(apply(candidate, src) - dst, axis=1)
        inliers = residuals < threshold
        # MSAC cost: inliers pay their squared residual, outliers the threshold's
        cost = float((np.minimum(residuals, threshold) ** 2).sum())
        if cost < best_cost:
            best_cost, best = cost, inliers
    if best.sum() < 3:
        raise ValueError("no transform has three or more consistent pairs")
    transform = umeyama(src[best], dst[best], with_scale)
    # two rounds of re-selecting the consensus against the refit, so it is not pinned to one sample
    for _ in range(2):
        residuals = np.linalg.norm(apply(transform, src) - dst, axis=1)
        best = residuals < threshold
        transform = umeyama(src[best], dst[best], with_scale)
    residuals = np.linalg.norm(apply(transform, src) - dst, axis=1)
    return RobustFit(transform, residuals < threshold, residuals)


def huber_refit(
    src: Floats,
    dst: Floats,
    initial: Sim3,
    with_scale: bool,
    huber: float,
    cutoff: float,
    weights: Floats | None = None,
    iterations: int = 10,
) -> RobustFit:
    """Iteratively reweighted Umeyama: Huber weights, and pairs beyond `cutoff` dropped outright."""
    transform = initial
    base = np.ones(len(src)) if weights is None else weights
    for _ in range(iterations):
        residuals = np.linalg.norm(apply(transform, src) - dst, axis=1)
        keep = residuals < cutoff
        if keep.sum() < 3:
            break
        w = base * np.where(residuals <= huber, 1.0, huber / np.maximum(residuals, 1e-12))
        transform = umeyama(src[keep], dst[keep], with_scale, w[keep])
    residuals = np.linalg.norm(apply(transform, src) - dst, axis=1)
    return RobustFit(transform, residuals < cutoff, residuals)


def pose_error(
    rotation: Floats, centre: Floats, reference_rotation: Floats, reference_centre: Floats
) -> tuple[float, float]:
    """(translation error, rotation error in degrees) of a pose against a reference pose."""
    return (
        float(np.linalg.norm(centre - reference_centre)),
        rotation_angle_deg(rotation.T @ reference_rotation),
    )


def relative_pose(rotation_i: Floats, centre_i: Floats, rotation_j: Floats, centre_j: Floats) -> tuple[Floats, Floats]:
    """Pose j in camera i's frame: (rotation i_from_j, j's centre in camera i's coordinates)."""
    return rotation_i.T @ rotation_j, rotation_i.T @ (centre_j - centre_i)


def look_at_rotation(forward: Floats, up: Floats) -> Floats:
    """world_from_camera for an OpenCV camera (x right, y down, z forward) looking along `forward`."""
    f = forward / np.linalg.norm(forward)
    right = np.cross(f, up)
    if np.linalg.norm(right) < 1e-9:
        # looking straight along `up`: any right vector perpendicular to it will do
        right = np.cross(f, np.array([1.0, 0.0, 0.0]) if abs(f[0]) < 0.9 else np.array([0.0, 1.0, 0.0]))
    right /= np.linalg.norm(right)
    down = np.cross(f, right)
    return np.column_stack([right, down, f])
