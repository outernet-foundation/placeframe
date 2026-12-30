"""The rough path from consecutive frames, the retrieval limit judged on it, and the jump check."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import numpy as np
import pytest
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from pycolmap import Camera, Database, Image, Rigid3d, Rotation3d, TwoViewGeometry
from reconstructor import rough_path
from reconstructor.metrics_builder import MetricsBuilder
from reconstructor.pairs import Pair, PairSource
from reconstructor.rig import Rig
from reconstructor.rough_path import (
    FrameMatches,
    RoughPath,
    chain,
    check_can_limit,
    limit_lookalikes,
    path_jumps,
    relative_pose,
)
from scipy.spatial.transform import Rotation

Floats = NDArray[np.float64]

STEP_MS = 1000


def _walk(n: int) -> tuple[Rotation, Floats]:
    """A walk down a corridor whose pace varies, turning a little: (world_from_rig, centres)."""
    pace = 1.0 + 0.3 * np.sin(np.arange(n))
    along = np.concatenate([[0.0], np.cumsum(pace[:-1])])
    centres = np.column_stack([0.2 * np.sin(along / 3), 0.02 * along, along])
    turns = Rotation.from_euler("yx", np.column_stack([10 * np.sin(along / 4), 2 * np.cos(along)]), degrees=True)
    return turns, centres


def _matches(
    world_from_rig: Rotation, centres: Floats, i: int, points: Floats, rng: np.random.Generator, wrong: float = 0.0
) -> FrameMatches:
    """What frames i and i + 1 both see of `points`, within 15 m, with a share of matches wrong."""
    seen = np.flatnonzero(
        (np.linalg.norm(points - centres[i], axis=1) < 15) & (np.linalg.norm(points - centres[i + 1], axis=1) < 15)
    )

    def rays(frame: int, which: NDArray[np.intp]) -> Floats:
        axes: Floats = np.asarray(world_from_rig.as_matrix(), dtype=np.float64)[frame]
        local: Floats = (points[which] - centres[frame]) @ axes
        local = local / np.linalg.norm(local, axis=1, keepdims=True) + rng.normal(0, 5e-4, local.shape)
        return local / np.linalg.norm(local, axis=1, keepdims=True)

    other = np.where(rng.random(len(seen)) < wrong, rng.permutation(seen), seen)
    return FrameMatches(rays(i, seen), rays(i + 1, other), seen.astype(np.int64), other.astype(np.int64))


def _scene(n: int) -> tuple[Rotation, Floats, Floats, np.random.Generator]:
    rng = np.random.default_rng(1)
    world_from_rig, centres = _walk(n)
    points = np.column_stack([
        rng.choice([-3.0, 3.0], 4000) + rng.normal(0, 0.3, 4000),
        rng.uniform(-2, 3, 4000),
        rng.uniform(-10, centres[-1, 2] + 10, 4000),
    ])
    return world_from_rig, centres, points, rng


def test_relative_pose_survives_wrong_matches() -> None:
    world_from_rig, centres, points, rng = _scene(6)
    pose = relative_pose(_matches(world_from_rig, centres, 2, points, rng, wrong=0.3))
    assert pose is not None
    rotation, direction = pose
    truth = world_from_rig[3].inv() * world_from_rig[2]
    step = world_from_rig[3].inv().apply(centres[2] - centres[3])
    assert np.degrees((Rotation.from_matrix(rotation) * truth.inv()).magnitude()) < 0.2
    assert np.degrees(np.arccos(np.clip(direction @ step / np.linalg.norm(step), -1, 1))) < 1.0


def test_chain_follows_the_walk_at_one_scale() -> None:
    n = 25
    world_from_rig, centres, points, rng = _scene(n)
    path = chain([_matches(world_from_rig, centres, i, points, rng, wrong=0.2) for i in range(n - 1)])
    assert set(path.stretch) == {0}
    # The path starts at the first frame's own pose and takes the first step as its unit.
    unit = np.linalg.norm(centres[1] - centres[0])
    expected = world_from_rig[0].inv().apply(centres - centres[0]) / unit
    assert np.linalg.norm(path.position - expected, axis=1).max() * unit < 0.05 * centres[-1, 2]


def test_a_step_without_matches_starts_a_new_stretch() -> None:
    n = 10
    world_from_rig, centres, points, rng = _scene(n)
    steps: list[FrameMatches | None] = [_matches(world_from_rig, centres, i, points, rng) for i in range(n - 1)]
    steps[4] = None
    path = chain(steps)
    assert path.stretch.tolist() == [0] * 5 + [1] * 5
    np.testing.assert_array_equal(path.position[5], np.zeros(3))


def _registered(centres: Floats, times_ms: NDArray[np.int64], rig_id: str = "rig0") -> list[tuple[str, int, Rigid3d]]:
    rng = np.random.default_rng(0)
    out: list[tuple[str, int, Rigid3d]] = []
    for centre, time in zip(centres, times_ms, strict=True):
        rotation = Rotation.random(random_state=int(rng.integers(1000))).as_matrix()
        out.append((
            rig_id,
            int(time),
            Rigid3d(rotation=Rotation3d(matrix=rotation), translation=(-rotation @ centre).reshape(3, 1)),
        ))
    return out


def test_a_steady_walk_with_a_pause_has_no_jumps() -> None:
    _, centres = _walk(40)
    centres[20:] -= centres[20] - centres[19]  # stands still for one frame
    assert path_jumps(_registered(centres, np.arange(40) * STEP_MS)) == []


def test_a_fold_is_found_at_both_its_ends() -> None:
    _, centres = _walk(60)
    centres[20:45, 2] -= 24.0
    assert path_jumps(_registered(centres, np.arange(60) * STEP_MS)) == [20 * STEP_MS, 45 * STEP_MS]


def test_frames_missing_from_the_map_are_not_a_jump() -> None:
    _, centres = _walk(60)
    kept = np.r_[0:20, 32:60]
    assert path_jumps(_registered(centres[kept], kept * STEP_MS)) == []


def test_two_walks_in_one_map_are_not_joined() -> None:
    _, centres = _walk(30)
    times = np.arange(30) * STEP_MS
    second = _registered(centres + [500.0, 0.0, 0.0], times + 30 * STEP_MS, "rig1")
    assert path_jumps(_registered(centres, times) + second) == []


def test_the_limit_drops_only_far_retrieval_pairs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "database.db"
    # Frames 1 m apart; the path breaks before frame 40, so nothing on its far side can be judged.
    names = [f"rig0/camera0/{i * STEP_MS}.jpg" for i in range(45)]
    pairs = [
        Pair(names[0], names[1], PairSource.SEQUENTIAL),
        Pair(names[0], names[30], PairSource.SEQUENTIAL),
        Pair(names[0], names[7], PairSource.RETRIEVAL),
        Pair(names[0], names[24], PairSource.RETRIEVAL),
        Pair(names[0], names[42], PairSource.RETRIEVAL),
    ]
    verified = TwoViewGeometry()
    verified.inlier_matches = np.zeros((40, 2), dtype=np.uint32)  # pyright: ignore[reportAttributeAccessIssue] — the stub fixes the second axis at Literal[2]
    database = Database.open(str(path))  # pyright: ignore[reportUnknownMemberType] — upstream stub uses unparameterized os.PathLike
    camera = database.write_camera(Camera(model="PINHOLE", width=10, height=10, params=[5, 5, 5, 5]))
    ids = {name: database.write_image(Image(name=name, camera_id=camera)) for name in names}
    for pair in pairs:
        database.write_two_view_geometry(ids[pair.image_a], ids[pair.image_b], verified)
    database.close()

    half_metre_units = RoughPath(
        np.repeat(np.eye(3)[None], 45, axis=0),
        np.arange(45, dtype=np.float64)[:, None] * np.array([0.0, 0.0, 2.0]),
        np.array([0] * 40 + [1] * 5, dtype=np.intp),
    )

    def no_matches(*_: object) -> list[FrameMatches | None]:
        return []

    def given_path(_: object) -> RoughPath:
        return half_metre_units

    def given_scale(_: object, members: NDArray[np.intp], *__: object) -> float | str:
        return 0.5 if len(members) >= 20 else "too short"

    monkeypatch.setattr(rough_path, "_step_matches", no_matches)
    monkeypatch.setattr(rough_path, "chain", given_path)
    monkeypatch.setattr(rough_path, "_stretch_scale", given_scale)
    rig = cast(Rig, SimpleNamespace(frame_poses={str(i * STEP_MS): None for i in range(45)}))
    metrics = MetricsBuilder()
    count = limit_lookalikes(path, ids, pairs, {"rig0": rig}, tmp_path, 8.0, metrics)

    assert (count.dropped, count.kept, count.unjudged) == (1, 1, 1)
    assert metrics.metrics.retrieval_pairs_dropped_by_path == 1
    database = Database.open(str(path))  # pyright: ignore[reportUnknownMemberType] — upstream stub uses unparameterized os.PathLike
    left = [
        len(database.read_two_view_geometry(ids[p.image_a], ids[p.image_b]).inlier_matches) > 0  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
        for p in pairs
    ]
    database.close()
    assert left == [True, True, True, False, True]


def test_a_capture_without_an_imu_is_refused(tmp_path: Path) -> None:
    rig = cast(Rig, SimpleNamespace(spherical_expansion=object()))
    with pytest.raises(ValueError, match="carries its IMU"):
        check_can_limit({"rig0": rig}, tmp_path)
