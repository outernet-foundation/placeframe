"""Method A's localizations against the BLK ground truth.

Three views of the same errors, from least to most dependent on the alignment:

- relative: for every pair of test images, A's pose of one in the other's frame against the
  ground truth's. The map's arbitrary frame cancels, so no alignment enters at all; binned by how
  far apart the two images are, it shows how the map's distortion grows with distance.
- absolute, held-out: each test image's error after a rigid alignment refit without any pair whose
  map image lies within `exclude_radius_m` of that test image -- the fit never saw the place it is
  judged on.
- absolute, global: the registration's own transform. Its exclusion radius already kept the test
  regions out; this is the number to quote beside the held-out one, which should be close to it.
- absolute, deployment (optional): a transform the caller supplies -- e.g. from surveyed tags --
  standing for how a real deployment would anchor the map.

Failures count: a test image A failed on is a miss in every recall figure, never silently dropped.
Test images whose ground truth was rejected are dropped, and counted, since they say nothing about A.
"""

from __future__ import annotations

import csv
import json
from itertools import pairwise
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import matplotlib as mpl
import numpy as np
from core.axis_convention import change_basis_opencv_from_unity_pose
from scipy.spatial.transform import Rotation

from .geometry import (
    Floats,
    Sim3,
    apply,
    huber_refit,
    pose_error,
    relative_pose,
    rotation_angle_deg,
    sim3_from_record,
    transform_pose,
)
from .register import PAIRS_FILE, REGISTRATION_FILE

mpl.use("Agg")
from matplotlib import pyplot as plt  # noqa: E402 -- backend must be selected before pyplot import

RECALL_THRESHOLDS = ((0.05, 2.0), (0.10, 5.0), (0.25, 10.0))
DISTANCE_BINS_M = (0.0, 2.0, 5.0, 10.0, 20.0, float("inf"))


@dataclass(frozen=True)
class Pose:
    rotation: Floats  # world_from_camera, OpenCV camera axes
    centre: Floats


def read_method_a(results: Path, axis_convention: str) -> dict[str, Pose | None]:
    """howard-test localize's results.json, by filename; None for a failed localization."""
    data = json.loads(results.read_text())
    poses: dict[str, Pose | None] = {}
    for entry in data["images"]:
        if entry.get("status") != "ok":
            poses[entry["filename"]] = None
            continue
        position = entry["position"]
        centre = np.array([position["x"], position["y"], position["z"]], dtype=np.float64)
        rotation = Rotation.from_quat(entry["quaternion_xyzw"]).as_matrix()
        if axis_convention.upper() == "UNITY":
            centre, rotation = change_basis_opencv_from_unity_pose(centre, rotation)
        poses[entry["filename"]] = Pose(rotation, centre)
    return poses


def read_ground_truth(path: Path) -> tuple[dict[str, Pose], dict[str, dict[str, Any]], int]:
    """(poses of the accepted images, their records, how many were rejected or failed)."""
    data = json.loads(path.read_text())
    poses: dict[str, Pose] = {}
    records: dict[str, dict[str, Any]] = {}
    dropped = 0
    for name, record in data["images"].items():
        if record.get("status") != "ok":
            dropped += 1
            continue
        poses[name] = Pose(np.asarray(record["rotation"]), np.asarray(record["centre"]))
        records[name] = record
    return poses, records, dropped


def _summary(errors: list[tuple[float, float] | None]) -> dict[str, Any]:
    found = [e for e in errors if e is not None]
    summary: dict[str, Any] = {"images": len(errors), "localized": len(found)}
    if found:
        t = np.array([e[0] for e in found])
        r = np.array([e[1] for e in found])
        summary |= {
            "translation_median_m": float(np.median(t)),
            "translation_p90_m": float(np.percentile(t, 90)),
            "rotation_median_deg": float(np.median(r)),
            "rotation_p90_deg": float(np.percentile(r, 90)),
        }
    summary["recall"] = {
        f"{int(dt * 100)}cm_{dr:g}deg": sum(1 for e in found if e[0] <= dt and e[1] <= dr) / max(len(errors), 1)
        for dt, dr in RECALL_THRESHOLDS
    }
    return summary


def _absolute(
    transform_for: Callable[[str], Sim3], method_a: dict[str, Pose | None], truth: dict[str, Pose]
) -> dict[str, tuple[float, float] | None]:
    errors: dict[str, tuple[float, float] | None] = {}
    for name, reference in truth.items():
        pose = method_a.get(name)
        if pose is None:
            errors[name] = None
            continue
        rotation, centre = transform_pose(transform_for(name), pose.rotation, pose.centre)
        errors[name] = pose_error(rotation, centre, reference.rotation, reference.centre)
    return errors


def held_out_transforms(
    registration: dict[str, Any], pairs: dict[str, Any], truth: dict[str, Pose], radius: float
) -> tuple[dict[str, Sim3], dict[str, int]]:
    """Per test image, the registration refit without the pairs from map images near it."""
    settings = registration["settings"]
    with_scale = registration["primary"] == "sim3"
    base = sim3_from_record(registration["transform"])
    usable = ~pairs["excluded"]
    centres = apply(base, pairs["image_centres_map"])
    transforms: dict[str, Sim3] = {}
    removed: dict[str, int] = {}
    for name, reference in truth.items():
        keep = usable & (np.linalg.norm(centres - reference.centre, axis=1) >= radius)
        removed[name] = int((usable & ~keep).sum())
        fit = huber_refit(
            pairs["map_points"][keep],
            pairs["blk_points"][keep],
            base,
            with_scale,
            float(settings["huber_m"]),
            float(settings["threshold_m"]),
        )
        transforms[name] = fit.transform
    return transforms, removed


def relative_errors(method_a: dict[str, Pose | None], truth: dict[str, Pose], scale: float) -> list[dict[str, Any]]:
    """Every pair both A and the ground truth placed: A's relative pose against the truth's."""
    names = [n for n in truth if method_a.get(n) is not None]
    rows: list[dict[str, Any]] = []
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            pa, pb = method_a[a], method_a[b]
            assert pa is not None and pb is not None
            ra, ta = relative_pose(pa.rotation, pa.centre, pb.rotation, pb.centre)
            rg, tg = relative_pose(truth[a].rotation, truth[a].centre, truth[b].rotation, truth[b].centre)
            rows.append({
                "a": a,
                "b": b,
                "distance_m": float(np.linalg.norm(tg)),
                # free of either camera's rotation error: only the map's scale and distortion move it
                "distance_error_m": float(abs(scale * np.linalg.norm(ta) - np.linalg.norm(tg))),
                # in camera a's frame, so a's rotation error times the distance is part of it
                "translation_error_m": float(np.linalg.norm(scale * ta - tg)),
                "rotation_error_deg": rotation_angle_deg(ra.T @ rg),
            })
    return rows


def _binned(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    bins: list[dict[str, Any]] = []
    for lo, hi in pairwise(DISTANCE_BINS_M):
        inside = [r for r in rows if lo <= r["distance_m"] < hi]
        if not inside:
            continue
        t = np.array([r["translation_error_m"] for r in inside])
        r_ = np.array([r["rotation_error_deg"] for r in inside])
        d = np.array([r["distance_error_m"] for r in inside])
        bins.append({
            "distance_m": [lo, hi],
            "pairs": len(inside),
            "distance_error_median_m": float(np.median(d)),
            "distance_error_p90_m": float(np.percentile(d, 90)),
            "translation_median_m": float(np.median(t)),
            "translation_p90_m": float(np.percentile(t, 90)),
            "translation_median_relative": float(np.median(t / np.maximum([r["distance_m"] for r in inside], 1e-6))),
            "rotation_median_deg": float(np.median(r_)),
        })
    return bins


def evaluate(
    method_a: dict[str, Pose | None],
    truth: dict[str, Pose],
    truth_records: dict[str, dict[str, Any]],
    truth_dropped: int,
    registration: dict[str, Any],
    pairs: dict[str, Any],
    exclude_radius_m: float,
    deployment: Sim3 | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    missing = sorted(set(truth) - set(method_a))
    if missing:
        raise ValueError(f"method A has no result for {len(missing)} ground-truth image(s): {', '.join(missing[:5])}")
    base = sim3_from_record(registration["transform"])
    held_out, removed = held_out_transforms(registration, pairs, truth, exclude_radius_m)
    alignments: dict[str, dict[str, tuple[float, float] | None]] = {
        "held_out": _absolute(held_out.__getitem__, method_a, truth),
        "global": _absolute(lambda _name: base, method_a, truth),
    }
    if deployment is not None:
        fixed: Sim3 = deployment
        alignments["deployment"] = _absolute(lambda _name: fixed, method_a, truth)

    # A relative translation is in the map's units: scaled by the registration's own scale, which is
    # 1 for a metric map's SE(3) and the fitted scale otherwise.
    relative = relative_errors(method_a, truth, base[0])

    sigma = np.array([truth_records[n]["sigma_position_m"] for n in truth])
    sigma_rotation = np.array([truth_records[n]["sigma_rotation_deg"] for n in truth])
    report: dict[str, Any] = {
        "test_images": len(truth) + truth_dropped,
        "ground_truth_accepted": len(truth),
        "ground_truth_rejected": truth_dropped,
        "ground_truth_precision": {
            "sigma_position_median_m": float(np.median(sigma)) if len(sigma) else None,
            "sigma_position_p90_m": float(np.percentile(sigma, 90)) if len(sigma) else None,
            "sigma_rotation_median_deg": float(np.median(sigma_rotation)) if len(sigma) else None,
        },
        "absolute": {name: _summary(list(errors.values())) for name, errors in alignments.items()},
        "relative_by_distance": _binned(relative),
        "registration": {
            "primary": registration["primary"],
            "scale_error": registration["scale_error"],
            "pairs_inliers": int(pairs["inliers"].sum()),
            "held_out_radius_m": exclude_radius_m,
            "held_out_pairs_removed_median": float(np.median(list(removed.values()))) if removed else 0.0,
        },
    }
    median_a = report["absolute"]["held_out"].get("translation_median_m")
    median_sigma = report["ground_truth_precision"]["sigma_position_median_m"]
    if median_a and median_sigma:
        # how much of A's measured error the ground truth's own could explain
        report["ground_truth_to_a_ratio"] = median_sigma / median_a

    per_image: list[dict[str, Any]] = []
    for name in truth:
        row: dict[str, Any] = {"filename": name, "a_localized": method_a[name] is not None}
        for alignment, errors in alignments.items():
            error = errors[name]
            row[f"{alignment}_translation_m"] = error[0] if error else None
            row[f"{alignment}_rotation_deg"] = error[1] if error else None
        record = truth_records[name]
        row |= {
            "gt_inliers": record["num_inliers"],
            "gt_sigma_position_m": record["sigma_position_m"],
            "gt_station_spread_m": record.get("station_spread_m"),
            "held_out_pairs_removed": removed[name],
        }
        per_image.append(row)
    return report, per_image, relative


def load_registration(directory: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    registration = json.loads((directory / REGISTRATION_FILE).read_text())
    with np.load(directory / PAIRS_FILE) as data:
        pairs = {key: data[key] for key in data.files}
    return registration, pairs


def write_report(
    directory: Path, report: dict[str, Any], per_image: list[dict[str, Any]], relative: list[dict[str, Any]]
) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "report.json").write_text(json.dumps(report, indent=2))
    for name, rows in (("per_image.csv", per_image), ("relative.csv", relative)):
        if not rows:
            continue
        with (directory / name).open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    _plot(directory / "errors.png", per_image, relative)


def _plot(path: Path, per_image: list[dict[str, Any]], relative: list[dict[str, Any]]) -> None:
    fig, (cdf, rel) = plt.subplots(1, 2, figsize=(11, 4.2))  # pyright: ignore[reportUnknownMemberType]
    for alignment in ("held_out", "global", "deployment"):
        values = sorted(
            r[f"{alignment}_translation_m"] for r in per_image if r.get(f"{alignment}_translation_m") is not None
        )
        if not values:
            continue
        # failures sit beyond the axis, so the curve tops out at the localized fraction
        cdf.step(
            values, np.arange(1, len(values) + 1) / len(per_image), where="post", label=alignment.replace("_", "-")
        )
    sigma = sorted(r["gt_sigma_position_m"] for r in per_image)
    if sigma:
        cdf.step(
            sigma,
            np.arange(1, len(sigma) + 1) / len(sigma),
            where="post",
            linestyle="--",
            color="grey",
            label="ground-truth sigma",
        )
    cdf.set_xscale("log")
    cdf.set_xlabel("position error (m)")
    cdf.set_ylabel("fraction of test images")
    cdf.set_title("Absolute error")
    cdf.legend()
    cdf.grid(visible=True, alpha=0.3)
    if relative:
        distance = [r["distance_m"] for r in relative]
        rel.scatter(distance, [r["translation_error_m"] for r in relative], s=6, alpha=0.5, label="relative position")
        rel.scatter(distance, [r["distance_error_m"] for r in relative], s=6, alpha=0.5, label="distance only")
        rel.set_xlabel("distance between the two test images (m)")
        rel.set_ylabel("error (m)")
        rel.legend()
        rel.set_title("Relative error, no alignment")
        rel.grid(visible=True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(path, dpi=120)  # pyright: ignore[reportUnknownMemberType]
    plt.close(fig)
