"""BLK360 G1 job data as Cyclone FIELD 360 keeps it on the phone: raw scans, raw photos, metadata.

A job folder (copied off the phone with `ifuse -s`) holds `databases/volluto.dba` and
`files/raw/<setup id>/{points,color.N}`. Nothing here needs Leica's desktop software.

Frames: a setup's points are in its scanner frame, z up along the scanner's spin axis,
right-handed (x = r sin e cos h, y = r sin e sin h, z = r cos e). The scanner is not levelled in
hardware; `level` finds gravity from the scene. The photos are stored mirrored, so the
photo-laser model below is written against the y-reflected points (see `colourize`).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 -- variable-length point sets, not worth shape-branding

Floats = NDArray[np.float64]

# The camera-to-laser model of a G1 (photo world_from_camera in OpenCV axes, against the
# y-reflected laser points): R_cam = F_R @ R_leica @ diag(-1,-1,1), c_cam = -F_R @ t_leica + b, with
# R_leica/t_leica the photo's stored Transformation (column-major). Fitted once by PnP of 8 photos
# against laser-intensity renders (indoor scans 8b/8e and outdoor 8f, Dec 2026); it is a constant of
# the instrument: setups fitted on their own agree to 0.45 deg, and an outdoor scan took it unchanged.
PHOTO_MODEL_F_R = np.array([
    [-0.005530001150188311, -0.00029202863874841836, -0.999984666785723],
    [0.9999805349694029, 0.0028878528681011905, -0.005530821649561988],
    [0.0028894237463517433, -0.9999957875036707, 0.00027605312471974544],
])
PHOTO_MODEL_B = np.array([0.00042566302684020867, -0.0011147343137292197, -0.0015268559622283605])
_D = np.diag([-1.0, -1.0, 1.0])
_MIRROR = np.array([1.0, -1.0, 1.0])

# The vertical sweep a G1 covers, for the angular step of its grid (every record, sky included).
SWEEP_VERTICAL_DEG = 300.0


@dataclass(frozen=True)
class Setup:
    id: str
    name: str
    created: int
    tilt: Floats  # 4x4 TiltMatrix as recorded (informational: levelling is redone from the scene)


@dataclass(frozen=True)
class Photo:
    path: Path
    index: int
    width: int
    height: int
    projection: Floats  # 4x4 OpenGL, as stored (column-major)
    transformation: Floats  # 4x4 camera->scanner, as stored (column-major)


def is_job(path: Path) -> bool:
    return (path / "databases" / "volluto.dba").is_file() and (path / "files" / "raw").is_dir()


def _db(job: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{job / 'databases' / 'volluto.dba'}?mode=ro", uri=True)


def setups(job: Path) -> list[Setup]:
    """The job's setups that have raw points, oldest first."""
    with _db(job) as c:
        rows = c.execute("select Id_Remote, Name, Created, TiltMatrix from MultiScanSetup").fetchall()
    out = [
        Setup(str(rid), name or str(rid)[:4], int(created), np.array(str(tilt).split(), float).reshape(4, 4))
        for rid, name, created, tilt in rows
    ]
    return sorted((s for s in out if (job / "files" / "raw" / s.id / "points").is_file()), key=lambda s: s.created)


def photos(job: Path, setup_id: str) -> list[Photo]:
    with _db(job) as c:
        rows = c.execute(
            "select r.Ref, i.Width, i.Height, i.Projection, i.Transformation from Raw r "
            "join ImageInfo i on r.Id_ImageInfo = i.Id where r.Type='color' and r.Ref like ?",
            (f"raw/{setup_id}/%",),
        ).fetchall()
    out = [
        Photo(
            job / "files" / ref,
            int(ref.rsplit(".", 1)[1]),
            int(w),
            int(h),
            np.array(proj.split(), float).reshape(4, 4),
            np.array(tr.split(), float).reshape(4, 4),
        )
        for ref, w, h, proj, tr in rows
    ]
    return sorted(out, key=lambda p: p.index)


def load_photo(photo: Photo) -> NDArray[np.float32]:
    """Linear HDR RGB, float16 on disk."""
    return np.fromfile(photo.path, dtype=np.float16).reshape(photo.height, photo.width, 3).astype(np.float32)


def record_count(job: Path, setup_id: str) -> int:
    return (job / "files" / "raw" / setup_id / "points").stat().st_size // 16


def angular_step_deg(job: Path, setup_id: str) -> float:
    """Grid spacing from the full record count (outdoors under half the records return)."""
    return float(np.degrees(np.sqrt(4 * np.pi * (SWEEP_VERTICAL_DEG / 360) / record_count(job, setup_id))))


def load_points(job: Path, setup_id: str) -> tuple[Floats, NDArray[np.float32]]:
    """(xyz in the scanner frame, intensity 0..1) of a setup's returns.

    Records are float32 (horizontal angle, mirror angle, range m, intensity); range 0 is no return.
    """
    raw = np.fromfile(job / "files" / "raw" / setup_id / "points", dtype=np.float32).reshape(-1, 4)
    raw = raw[raw[:, 2] > 0]
    h, m, r = (raw[:, k].astype(np.float64) for k in range(3))
    e = m + np.pi
    xyz = np.c_[r * np.sin(e) * np.cos(h), r * np.sin(e) * np.sin(h), r * np.cos(e)]
    return xyz, raw[:, 3].copy()


def _grey8(values: NDArray[Any]) -> NDArray[np.uint8]:
    lo, hi = np.percentile(values, [1, 99])
    return (np.clip((values - lo) / max(hi - lo, 1e-9), 0, 1) * 255).astype(np.uint8)


def _pinhole(photo: Photo) -> tuple[float, float, float, float]:
    p = photo.projection.T
    w, h = photo.width, photo.height
    return p[0, 0] * w / 2, p[1, 1] * h / 2, w / 2 * (1 + p[0, 2]), h / 2 * (1 - p[1, 2])


def colourize(
    job: Path, setup_id: str, xyz: Floats, intensity: NDArray[np.float32], log: Callable[[str], None] = print
) -> tuple[NDArray[np.uint8], NDArray[np.int16]]:
    """Each point's colour from the photo that sees it nearest that photo's centre.

    A depth test against each photo's own laser depth buffer keeps foreground surfaces from
    painting the background. Points no photo sees keep the laser intensity as grey (source -1).
    One tone map per setup: median luminance to mid-grey, Reinhard roll-off, gamma 2.2.
    """
    mirrored = xyz * _MIRROR  # the photos are stored mirrored; the model is written against these
    n = len(xyz)
    best = np.full(n, np.inf)
    hdr = np.zeros((n, 3), np.float32)
    source = np.full(n, -1, np.int16)
    for photo in photos(job, setup_id):
        t_leica = photo.transformation.T
        rotation = PHOTO_MODEL_F_R @ t_leica[:3, :3] @ _D
        centre = -PHOTO_MODEL_F_R @ t_leica[:3, 3] + PHOTO_MODEL_B
        fx, fy, cx, cy = _pinhole(photo)
        w, h, margin, scale = photo.width, photo.height, 8, 4
        pc = (mirrored - centre) @ rotation
        ahead = np.flatnonzero(pc[:, 2] > 0.3)
        q = pc[ahead]
        u = fx * q[:, 0] / q[:, 2] + cx
        v = fy * q[:, 1] / q[:, 2] + cy
        inside = (u >= margin) & (u < w - margin) & (v >= margin) & (v < h - margin)
        idx, u, v, depth = ahead[inside], u[inside], v[inside], np.linalg.norm(q[inside], axis=1)
        dw, dh = w // scale + 1, h // scale + 1
        cell = (v // scale).astype(int) * dw + (u // scale).astype(int)
        zbuf = np.full(dw * dh, np.inf)
        np.minimum.at(zbuf, cell, depth)
        visible = depth <= zbuf[cell] * 1.02 + 0.02
        idx, u, v = idx[visible], u[visible], v[visible]
        score = np.hypot((u - cx) / w, (v - cy) / h)
        better = score < best[idx]
        idx, u, v, score = idx[better], u[better], v[better], score[better]
        hdr[idx] = load_photo(photo)[v.astype(int), u.astype(int)]
        best[idx] = score
        source[idx] = photo.index
    coloured = source >= 0
    log(f"{setup_id[:4]}: {coloured.mean():.1%} of {n:,} points coloured from photos")
    scale_ = 0.35 / max(float(np.median(hdr[coloured].mean(1))) if coloured.any() else 1.0, 1e-6)
    x = np.maximum(hdr * scale_, 0)
    rgb = ((x * 1.4 / (1 + x)).clip(0, 1) ** (1 / 2.2) * 255).astype(np.uint8)
    rgb[~coloured] = _grey8(intensity)[~coloured, None]
    return rgb, source


def _rotation_to_z(u: Floats) -> Floats:
    u = u / np.linalg.norm(u)
    v = np.cross(u, [0.0, 0.0, 1.0])
    s, c = float(np.linalg.norm(v)), float(u[2])
    if s < 1e-12:
        return np.eye(3)
    k = np.array([[0, -v[2], v[1]], [v[2], 0, -v[0]], [-v[1], v[0], 0]]) / s
    a = np.arctan2(s, c)
    return np.eye(3) + np.sin(a) * k + (1 - np.cos(a)) * k @ k


def level(xyz: Floats) -> Floats:
    """Rotation that levels a scan: up is the direction most perpendicular to vertical surfaces' normals.

    The G1 is not levelled in hardware (2-4 deg outdoors); this agrees with the recorded
    TiltMatrix to about 0.4 deg.
    """
    import open3d as o3d

    rotation = np.eye(3)
    for _ in range(3):
        cloud = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(xyz @ rotation.T)).voxel_down_sample(0.15)
        cloud.estimate_normals(o3d.geometry.KDTreeSearchParamHybrid(radius=0.5, max_nn=40))
        normals, pts = np.asarray(cloud.normals), np.asarray(cloud.points)
        wall = (np.abs(normals[:, 2]) < 0.3) & (pts[:, 2] > -1.0) & (np.hypot(pts[:, 0], pts[:, 1]) < 50)
        _, vectors = np.linalg.eigh(normals[wall].T @ normals[wall])
        up = vectors[:, 0] * np.sign(vectors[2, 0])
        rotation = _rotation_to_z(up) @ rotation
    return rotation
