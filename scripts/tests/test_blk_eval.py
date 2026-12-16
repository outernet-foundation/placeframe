"""blk_eval against a synthetic site whose answers are known (scripts.blk_eval.synthetic)."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from scipy.spatial.transform import Rotation
from scripts.blk_eval import crops as crop_module
from scripts.blk_eval import evaluate, ground_truth, register, stations, synthetic
from scripts.blk_eval.correspond import extract_crops
from scripts.blk_eval.features import SiftMatcher
from scripts.blk_eval.geometry import (
    apply,
    huber_refit,
    inverse,
    ransac_sim3,
    rotation_angle_deg,
    sim3_from_record,
)

CROP_SIZE = 512


def _random_sim3(rng: np.random.Generator) -> tuple[float, np.ndarray, np.ndarray]:
    return float(rng.uniform(0.5, 2.0)), Rotation.random(random_state=rng).as_matrix(), rng.normal(0, 5, 3)


def test_ransac_recovers_a_similarity_through_outliers() -> None:
    rng = np.random.default_rng(0)
    truth = _random_sim3(rng)
    src = rng.uniform(-10, 10, (600, 3))
    dst = apply(truth, src) + rng.normal(0, 0.01, src.shape)
    wrong = rng.random(len(src)) < 0.4
    dst[wrong] = rng.uniform(-20, 20, (int(wrong.sum()), 3))
    fit = ransac_sim3(src, dst, threshold=0.05, with_scale=True)
    refined = huber_refit(src, dst, fit.transform, True, 0.02, 0.05)
    s, rotation, t = refined.transform
    assert s == pytest.approx(truth[0], rel=1e-3)
    assert rotation_angle_deg(rotation.T @ truth[1]) < 0.05
    assert np.linalg.norm(t - truth[2]) < 0.02
    assert refined.inliers[~wrong].mean() > 0.99
    assert refined.inliers[wrong].mean() < 0.01


def test_relative_errors_ignore_the_maps_frame() -> None:
    """Carrying method A's poses by any rigid transform leaves the relative errors unchanged."""
    rng = np.random.default_rng(1)
    truth = {
        f"{k}.png": evaluate.Pose(Rotation.random(random_state=rng).as_matrix(), rng.normal(0, 4, 3)) for k in range(6)
    }
    noisy = {
        n: evaluate.Pose(
            p.rotation @ Rotation.from_rotvec(rng.normal(0, 0.01, 3)).as_matrix(), p.centre + rng.normal(0, 0.05, 3)
        )
        for n, p in truth.items()
    }
    _, rotation, t = _random_sim3(rng)
    moved: dict[str, evaluate.Pose | None] = {
        n: evaluate.Pose(rotation @ p.rotation, rotation @ p.centre + t) for n, p in noisy.items()
    }
    base = evaluate.relative_errors(dict(noisy.items()), truth, 1.0)
    shifted = evaluate.relative_errors(moved, truth, 1.0)
    for a, b in zip(base, shifted, strict=True):
        assert a["translation_error_m"] == pytest.approx(b["translation_error_m"], abs=1e-9)
        assert a["distance_error_m"] == pytest.approx(b["distance_error_m"], abs=1e-9)
        assert a["rotation_error_deg"] == pytest.approx(b["rotation_error_deg"], abs=1e-6)


@pytest.mark.parametrize("registered_by_matrix", [True, False])
def test_ptx_round_trip(tmp_path: Path, registered_by_matrix: bool) -> None:
    rng = np.random.default_rng(2)
    columns, rows = 20, 10
    local = rng.normal(0, 3, (columns * rows, 3))
    local[::7] = 0.0  # directions that returned nothing
    colors = rng.integers(0, 256, (columns * rows, 3), dtype=np.uint8)
    rotation = Rotation.from_euler("z", 30, degrees=True).as_matrix()
    centre = np.array([1.0, 2.0, 1.5])
    station = stations.Station("s", (1.0, rotation, centre), np.zeros((0, 3)), colors, (columns, rows))
    path = tmp_path / "s.ptx"
    if registered_by_matrix:
        stations.write_ptx(path, station, local, colors)
    else:
        # the other exporter convention: points already registered, identity matrix, header pose
        world = np.where(np.any(local != 0, axis=1, keepdims=True), local @ rotation.T + centre, 0.0)
        identity = stations.Station("s", (1.0, np.eye(3), np.zeros(3)), station.points, colors, (columns, rows))
        stations.write_ptx(path, identity, world, colors)
        lines = path.read_text().splitlines()
        lines[2] = " ".join(f"{v:.6f}" for v in centre)
        for k, axis in enumerate(rotation.T):
            lines[3 + k] = " ".join(f"{v:.6f}" for v in axis)
        path.write_text("\n".join(lines) + "\n")
    (read,) = stations.read_ptx(path)
    returned = np.any(local != 0, axis=1)
    assert np.allclose(read.centre, centre, atol=1e-5)
    assert np.allclose(read.world_from_station[1], rotation, atol=1e-5)
    assert np.allclose(read.points, local[returned] @ rotation.T + centre, atol=1e-4)
    assert np.array_equal(read.colors, colors[returned])


@pytest.fixture(scope="module")
def site() -> synthetic.Site:
    return synthetic.make_site(scan_columns=1200, scan_rows=500, map_images=16)


@pytest.fixture(scope="module")
def crops(site: synthetic.Site) -> list[crop_module.Crop]:
    return [c for s in site.stations for c in crop_module.render_station(s, size=CROP_SIZE)]


def test_lifted_points_lie_on_the_scene(site: synthetic.Site, crops: list[crop_module.Crop]) -> None:
    rng = np.random.default_rng(3)
    errors: list[np.ndarray] = []
    for crop in crops[::5]:
        pixels = rng.uniform(4, CROP_SIZE - 4, (500, 2))
        lifted, valid = crop_module.lift(crop, pixels)
        truth, _ = site.scene.cast(crop.centre, crop.rays(pixels[valid]))
        errors.append(np.linalg.norm(lifted[valid] - truth, axis=1))
        assert valid.mean() > 0.5
    error = np.concatenate(errors)
    assert np.median(error) < 0.003
    assert np.percentile(error, 99) < 0.03


def test_lifting_refuses_depth_edges(site: synthetic.Site) -> None:
    """Keypoints on the pillar's silhouette, where foreground meets wall, are not lifted."""
    station = site.stations[1]
    toward_pillar = (synthetic.PILLAR_LO + synthetic.PILLAR_HI) / 2 - station.centre
    yaw = float(np.degrees(np.arctan2(toward_pillar[1], toward_pillar[0])))
    (crop,) = crop_module.render_station(station, CROP_SIZE, 90.0, (yaw,), (0.0,))
    row = CROP_SIZE // 2
    jumps = np.flatnonzero(np.abs(np.diff(crop.range[row])) > 0.5)
    assert len(jumps) >= 2, "the pillar should show as a range step in the middle row"
    pixels = np.array([[c + 0.5 + dc, row + 0.5] for c in jumps for dc in (0.0, 1.0)])
    _, valid = crop_module.lift(crop, pixels)
    assert not valid.any()


def test_protocol_end_to_end(tmp_path: Path, site: synthetic.Site, crops: list[crop_module.Crop]) -> None:
    matcher = SiftMatcher()
    crop_features = extract_crops(matcher, crops)

    synthetic.write_test_images(site, tmp_path / "tests")
    camera = ground_truth.camera_from_intrinsics(site.width, site.height, None, site.focal, None)
    gt = ground_truth.ground_truth(matcher, crop_features, ground_truth.list_images(tmp_path / "tests"), camera)
    (tmp_path / "gt.json").write_text(json.dumps(gt))
    accepted = {n: r for n, r in gt["images"].items() if r["status"] == "ok"}
    assert len(accepted) >= 6
    for name, record in accepted.items():
        assert np.linalg.norm(np.asarray(record["centre"]) - site.test_poses[name][1]) < 0.01
        rotation_error = rotation_angle_deg(np.asarray(record["rotation"]).T @ site.test_poses[name][0])
        assert rotation_error < 0.2

    images = synthetic.make_map(site, tmp_path / "map", matcher.extract)
    synthetic.write_method_a(site, tmp_path / "a.json", position_noise_m=0.05, rotation_noise_deg=0.3)
    test_centres = np.asarray([r["centre"] for r in accepted.values()])
    settings = register.RegistrationSettings(coarse_images=6, fine_images=20, exclude_radius_m=1.0, metric=False)
    record, arrays = register.register(
        matcher,
        crop_features,
        images,
        lambda image: np.asarray(Image.open(tmp_path / "map" / image.name.replace("/", "__")).convert("RGB")),
        lambda image: image,
        settings,
        test_centres,
    )
    truth = inverse(synthetic.MAP_FROM_BLK)
    s, rotation, t = sim3_from_record(record["sim3"])
    assert s == pytest.approx(truth[0], rel=2e-3)
    assert rotation_angle_deg(rotation.T @ truth[1]) < 0.1
    assert np.linalg.norm(t - truth[2]) < 0.02
    assert record["scale_error"] == pytest.approx(truth[0] - 1.0, abs=2e-3)

    register.save(tmp_path / "reg", record, arrays)
    poses_a = evaluate.read_method_a(tmp_path / "a.json", "OPENCV")
    truth_poses, truth_records, dropped = evaluate.read_ground_truth(tmp_path / "gt.json")
    registration, pairs = evaluate.load_registration(tmp_path / "reg")
    report, per_image, _ = evaluate.evaluate(
        poses_a, truth_poses, truth_records, dropped, registration, pairs, 1.0, None
    )
    evaluate.write_report(tmp_path / "report", report, per_image, [])
    held_out = report["absolute"]["held_out"]
    # A's injected error: 5 cm RMS in position. The measurement should see about that, no less.
    assert held_out["localized"] == len(truth_poses) - (0 if next(iter(site.test_poses)) not in truth_poses else 1)
    assert 0.01 < held_out["translation_median_m"] < 0.09
    assert report["ground_truth_precision"]["sigma_position_median_m"] < 0.005
    assert (tmp_path / "report" / "errors.png").is_file()
