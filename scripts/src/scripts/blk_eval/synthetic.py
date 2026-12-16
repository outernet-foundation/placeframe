"""A synthetic site with known answers, for the tests and for `blk-eval demo`.

A textured room (z up, metres) with a pillar in it, ray-cast exactly: BLK stations are spherical
scans of it, test and map images are pinhole renders of it. The Insta360 "map" is its own frame --
the BLK frame carried by a known similarity, with noise on its points and, optionally, a slow
bend that a rigid alignment cannot remove. Method A's "localizations" are the true test poses
carried into the map frame with noise added and a few failures. So every stage's output can be
checked against the truth: crops against the scene, ground truth against the true poses, the
registration against the known similarity, and the evaluation against the noise that was added.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from math import radians, tan
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pycolmap
from numpy.typing import NDArray  # noqa: TID251 -- image-shaped arrays of varying size
from PIL import Image
from scipy.spatial.transform import Rotation

from .geometry import Floats, Sim3, apply, inverse, look_at_rotation, transform_pose
from .insta_map import MapImage
from .stations import Station

ROOM_LO = np.array([-7.0, -4.0, 0.0])
ROOM_HI = np.array([7.0, 4.0, 3.2])
PILLAR_LO = np.array([0.6, -0.6, 0.0])
PILLAR_HI = np.array([1.3, 0.1, 3.2])
TEXTURE_PX_PER_M = 120
UP = np.array([0.0, 0.0, 1.0])


def _texture(rng: np.random.Generator, shape: tuple[int, int]) -> NDArray[np.uint8]:
    """Blotchy multi-scale colour noise: plenty of corners at every scale a matcher looks at."""
    layers = np.zeros((*shape, 3), dtype=np.float32)
    for sigma, weight in ((1.5, 0.35), (5.0, 0.35), (18.0, 0.3)):
        noise = rng.normal(0, 1, (*shape, 3)).astype(np.float32)
        blurred = cv2.GaussianBlur(noise, (0, 0), sigma)
        layers += weight * blurred / (blurred.std() + 1e-6)
    image = 128 + 45 * layers
    return np.clip(image, 0, 255).astype(np.uint8)


@dataclass
class Scene:
    textures: list[NDArray[np.uint8]]  # one per face: room x-, x+, y-, y+, z-, z+, then pillar's six

    @classmethod
    def make(cls, seed: int = 0) -> Scene:
        rng = np.random.default_rng(seed)
        extent = np.concatenate([ROOM_HI - ROOM_LO, PILLAR_HI - PILLAR_LO])
        textures: list[NDArray[np.uint8]] = []
        for box in range(2):
            size = extent[3 * box : 3 * box + 3]
            for axis in range(3):
                others = [a for a in range(3) if a != axis]
                shape = (int(size[others[1]] * TEXTURE_PX_PER_M) + 2, int(size[others[0]] * TEXTURE_PX_PER_M) + 2)
                textures += [_texture(rng, shape), _texture(rng, shape)]
        return cls(textures)

    def cast(self, origin: Floats, directions: Floats) -> tuple[Floats, NDArray[np.uint8]]:
        """First hit along each ray: (points, colours). Every ray hits something; it is a closed room."""
        n = len(directions)
        d = np.where(np.abs(directions) < 1e-12, 1e-12, directions)
        # leaving the room: the far slab on each axis
        far = np.where(d > 0, ROOM_HI, ROOM_LO)
        t_axes = (far - origin) / d
        axis = np.argmin(t_axes, axis=1)
        t = t_axes[np.arange(n), axis]
        face: NDArray[np.int64] = 2 * axis + (d[np.arange(n), axis] > 0)
        # entering the pillar, if it is in the way
        t1 = (PILLAR_LO - origin) / d
        t2 = (PILLAR_HI - origin) / d
        t_near = np.minimum(t1, t2)
        enter = t_near.max(axis=1)
        leave = np.maximum(t1, t2).min(axis=1)
        hits = (enter <= leave) & (enter > 1e-6) & (enter < t)
        pillar_axis = np.argmax(t_near, axis=1)
        t = np.where(hits, enter, t)
        face = np.where(hits, 6 + 2 * pillar_axis + (d[np.arange(n), pillar_axis] < 0), face).astype(np.int64)
        points = origin + t[:, None] * directions
        colors = np.zeros((n, 3), dtype=np.uint8)
        for f in range(12):
            mask = face == f
            if not mask.any():
                continue
            lo = ROOM_LO if f < 6 else PILLAR_LO
            ax = (f % 6) // 2
            others = [a for a in range(3) if a != ax]
            texture = self.textures[f]
            u = (points[mask, others[0]] - lo[others[0]]) * TEXTURE_PX_PER_M
            v = (points[mask, others[1]] - lo[others[1]]) * TEXTURE_PX_PER_M
            colors[mask] = _bilinear(texture, u, v)
        return points, colors

    def render(self, rotation: Floats, centre: Floats, width: int, height: int, focal: float) -> NDArray[np.uint8]:
        """A pinhole image, 2x supersampled so the texture does not alias."""
        ss = 2
        xs = (np.arange(width * ss) + 0.5) / ss
        ys = (np.arange(height * ss) + 0.5) / ss
        grid_x, grid_y = np.meshgrid(xs, ys)
        cam = np.stack([(grid_x - width / 2) / focal, (grid_y - height / 2) / focal, np.ones_like(grid_x)], -1)
        rays = cam.reshape(-1, 3) @ rotation.T
        rays /= np.linalg.norm(rays, axis=1, keepdims=True)
        _, colors = self.cast(centre, rays)
        image = colors.reshape(height * ss, width * ss, 3).astype(np.float32)
        return image.reshape(height, ss, width, ss, 3).mean(axis=(1, 3)).astype(np.uint8)

    def scan(self, name: str, centre: Floats, heading_deg: float, columns: int, rows: int) -> Station:
        """A station: a spherical grid of returns from `centre`, the scanner turned by `heading_deg`."""
        rotation = Rotation.from_euler("z", heading_deg, degrees=True).as_matrix()
        azimuth: Floats = np.linspace(0.0, 2 * np.pi, columns, endpoint=False)
        elevation: Floats = np.linspace(float(np.radians(-60.0)), float(np.radians(90.0)), rows)
        az, el = np.meshgrid(azimuth, elevation, indexing="ij")  # column-major, as PTX stores it
        local = np.stack([np.cos(el) * np.cos(az), np.cos(el) * np.sin(az), np.sin(el)], -1).reshape(-1, 3)
        points, colors = self.cast(centre, local @ rotation.T)
        return Station(name, (1.0, rotation, centre.astype(np.float64)), points, colors, (columns, rows))


def _bilinear(texture: NDArray[np.uint8], u: Floats, v: Floats) -> NDArray[np.uint8]:
    h, w = texture.shape[:2]
    u = np.clip(u, 0, w - 1.001)
    v = np.clip(v, 0, h - 1.001)
    u0, v0 = np.floor(u).astype(int), np.floor(v).astype(int)
    fu, fv = (u - u0)[:, None], (v - v0)[:, None]
    t = texture.astype(np.float32)
    top = t[v0, u0] * (1 - fu) + t[v0, u0 + 1] * fu
    bottom = t[v0 + 1, u0] * (1 - fu) + t[v0 + 1, u0 + 1] * fu
    return (top * (1 - fv) + bottom * fv).astype(np.uint8)


# The site: stations, test images near them, a walk for the Insta360 map, and the truths.
STATION_CENTRES = (np.array([-3.5, -1.0, 1.4]), np.array([3.2, 1.5, 1.4]))
STATION_HEADINGS_DEG = (20.0, -35.0)
MAP_FROM_BLK: Sim3 = (
    1.02,
    Rotation.from_euler("zyx", [40.0, 2.0, -1.0], degrees=True).as_matrix(),
    np.array([5.0, -2.0, 0.3]),
)


def _yaw_pose(centre: Floats, yaw_deg: float, pitch_deg: float = 0.0) -> tuple[Floats, Floats]:
    yaw, pitch = radians(yaw_deg), radians(pitch_deg)
    forward = np.array([np.cos(pitch) * np.cos(yaw), np.cos(pitch) * np.sin(yaw), np.sin(pitch)])
    return look_at_rotation(forward, UP), centre


def bend(points: Floats, strength: float) -> Floats:
    """A slow distortion of the map: height drifting with x, as an uncorrected tilt in the walk would."""
    bent = points.copy()
    bent[:, 2] += strength * (points[:, 0] / 7.0) ** 2
    return bent


@dataclass(frozen=True)
class Site:
    scene: Scene
    stations: list[Station]
    test_poses: dict[str, tuple[Floats, Floats]]  # BLK frame
    map_poses: list[tuple[Floats, Floats]]  # BLK frame
    width: int
    height: int
    focal: float


def make_site(
    seed: int = 0,
    width: int = 480,
    height: int = 360,
    fov_deg: float = 80.0,
    scan_columns: int = 1800,
    scan_rows: int = 750,
    map_images: int = 24,
) -> Site:
    scene = Scene.make(seed)
    rng = np.random.default_rng(seed + 1)
    stations = [
        scene.scan(f"station{k}", centre, heading, scan_columns, scan_rows)
        for k, (centre, heading) in enumerate(zip(STATION_CENTRES, STATION_HEADINGS_DEG, strict=True))
    ]
    test_poses: dict[str, tuple[Floats, Floats]] = {}
    for k, centre in enumerate(STATION_CENTRES):
        for j in range(4):
            offset = rng.uniform([-1.0, -1.0, -0.3], [1.0, 1.0, 0.2])
            test_poses[f"test_{k}{j}.png"] = _yaw_pose(centre + offset, rng.uniform(0, 360), rng.uniform(-10, 10))
    walk = np.linspace([-5.5, -2.5, 1.6], [5.5, 2.5, 1.6], map_images)
    map_poses = [_yaw_pose(p, rng.uniform(0, 360), rng.uniform(-10, 10)) for p in walk]
    focal = (width / 2) / tan(radians(fov_deg) / 2)
    return Site(scene, stations, test_poses, map_poses, width, height, focal)


def write_test_images(site: Site, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, (rotation, centre) in site.test_poses.items():
        Image.fromarray(site.scene.render(rotation, centre, site.width, site.height, site.focal)).save(directory / name)


def make_map(
    site: Site,
    image_directory: Path,
    matcher_extract: Any,
    point_noise_m: float = 0.02,
    bend_m: float = 0.0,
    seed: int = 0,
) -> list[MapImage]:
    """The Insta360 stand-in: rendered map images, and SfM keypoints with noisy map-frame points.

    The SfM keypoints are the matcher's own keypoints on each map image, their 3D points the true
    surface point under them carried into the map frame -- what a well-converged SfM would hold.
    """
    rng = np.random.default_rng(seed + 2)
    image_directory.mkdir(parents=True, exist_ok=True)
    camera = pycolmap.Camera(
        model="PINHOLE",
        width=site.width,
        height=site.height,
        params=[site.focal, site.focal, site.width / 2, site.height / 2],
    )
    images: list[MapImage] = []
    for k, (rotation, centre) in enumerate(site.map_poses):
        name = f"rig0/camera0/{1000 + k}.png"
        pixels = site.scene.render(rotation, centre, site.width, site.height, site.focal)
        Image.fromarray(pixels).save(image_directory / name.replace("/", "__"))
        keypoints = matcher_extract(pixels).keypoints
        cam = np.column_stack([
            (keypoints[:, 0] - site.width / 2) / site.focal,
            (keypoints[:, 1] - site.height / 2) / site.focal,
            np.ones(len(keypoints)),
        ])
        rays = cam @ rotation.T
        rays /= np.linalg.norm(rays, axis=1, keepdims=True)
        surface, _ = site.scene.cast(centre, rays)
        surface = bend(surface, bend_m) + rng.normal(0, point_noise_m, surface.shape)
        map_rotation, map_centre = transform_pose(MAP_FROM_BLK, rotation, bend(centre[None], bend_m)[0])
        images.append(MapImage(name, camera, map_rotation, map_centre, keypoints, apply(MAP_FROM_BLK, surface)))
    return images


def write_method_a(
    site: Site,
    path: Path,
    position_noise_m: float = 0.05,
    rotation_noise_deg: float = 0.5,
    failures: int = 1,
    bend_m: float = 0.0,
    seed: int = 0,
) -> None:
    """A results.json in howard-test localize's shape: the true poses in the map frame, plus noise."""
    rng = np.random.default_rng(seed + 3)
    entries: list[dict[str, Any]] = []
    for index, (name, (rotation, centre)) in enumerate(site.test_poses.items()):
        if index < failures:
            entries.append({"index": index, "filename": name, "status": "failed", "error": "No localization match"})
            continue
        noisy_rotation = rotation @ Rotation.from_rotvec(rng.normal(0, radians(rotation_noise_deg), 3)).as_matrix()
        noisy_centre = bend(centre[None], bend_m)[0] + rng.normal(0, position_noise_m / np.sqrt(3), 3)
        map_rotation, map_centre = transform_pose(MAP_FROM_BLK, noisy_rotation, noisy_centre)
        entries.append({
            "index": index,
            "filename": name,
            "status": "ok",
            "position": {"x": map_centre[0], "y": map_centre[1], "z": map_centre[2]},
            "quaternion_xyzw": Rotation.from_matrix(map_rotation).as_quat().tolist(),
        })
    path.write_text(json.dumps({"run_id": "synthetic", "images": entries}, indent=2))


def blk_from_map() -> Sim3:
    return inverse(MAP_FROM_BLK)
