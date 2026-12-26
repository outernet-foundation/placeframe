"""Self-calibration on a synthetic walk: a camera with invented lens errors looks at random landmarks."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

from panorama import insv, insv_selfcal
from panorama.insv_correction import (
    PLANE_POWERS,
    RADIAL_POWERS,
    TERMS_PER_LENS,
    StitchCorrection,
    camera_rate,
    factory_rays,
)
from panorama.insv_selfcal import PARAMETERS, Recording, Sightings
from panorama.motion import Imu

LENS = insv.Lens(xi=1.948170, f=4619.13, k=(0.41673359, 1.16904235, -3.78381848))
CALIBRATION = insv.DualFisheye(
    lenses=(LENS, LENS),
    size=3840,
    scale=3840 / 5632,
    centres=((1912.3, 1924.8), (1928.4, 1926.6)),
    lens1_to_lens0=insv.HALF_TURN.copy(),
    fps=29.97,
    frame_count=30,
    seam_matches=0,
    seam_error_arcmin=None,
)
FRAMES, OFFSET_S = 24, -0.05


def _truth() -> StitchCorrection:
    """A few milliradians each of radial, along-theta and along-phi error, different per lens."""
    terms = np.zeros((2, TERMS_PER_LENS))
    radial, theta = len(RADIAL_POWERS), len(RADIAL_POWERS) + len(PLANE_POWERS)
    terms[0, 1], terms[1, 1] = 0.002, -0.0015
    terms[0, radial + PLANE_POWERS.index((1, 1))], terms[1, radial + PLANE_POWERS.index((0, 2))] = 0.02, -0.02
    terms[0, theta + PLANE_POWERS.index((2, 0))], terms[1, theta + PLANE_POWERS.index((1, 1))] = -0.015, 0.02
    return StitchCorrection(
        "camera", 0.0308, OFFSET_S, CALIBRATION.lens1_to_lens0, np.array([0.001, -0.003, 0.002]), terms
    )


def _walk() -> tuple[Recording, Sightings, np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(0)
    t = np.arange(-1.0, FRAMES + 1.0, 0.001)
    # turning about all three axes, at walking rates
    gyro = np.stack([0.4 * np.sin(1.3 * t), 0.5 + 0.4 * np.sin(0.9 * t + 1), 0.4 * np.sin(1.7 * t + 2)], -1)
    imu = Imu(t_s=t, accel=np.zeros_like(gyro), gyro=gyro)
    times = np.arange(FRAMES) + 0.1
    turns = Rotation.from_rotvec(gyro * 0.001)
    at, turn = Rotation.identity(), np.zeros((FRAMES, 3, 3))
    wanted = {int(np.searchsorted(t, x)): f for f, x in enumerate(times)}
    for k in range(len(t)):
        if k in wanted:
            turn[wanted[k]] = at.as_matrix()
        at = at * turns[k]
    centres = np.stack([0.9 * times, 0.1 * np.sin(times), 2 * np.sin(times / 5)], -1)
    recording = Recording(CALIBRATION, imu, times, 0.0308, np.array([0.0, 0.0, -0.0314]))
    points = centres[rng.integers(0, FRAMES, 700)] + rng.normal(size=(700, 3)) * 6
    velocity, rate = insv_selfcal.velocities(times, centres), camera_rate(imu, times + OFFSET_S)
    truth = _truth()
    rays: list[np.ndarray] = []
    frame: list[np.ndarray] = []
    lens: list[np.ndarray] = []
    point: list[np.ndarray] = []
    for f in range(FRAMES):
        for k in (0, 1):
            axis = np.array([0.0, 0.0, 1.0]) if k == 0 else CALIBRATION.lens1_to_lens0[:, 2]
            row, raw = np.zeros(len(points)), np.zeros((len(points), 3))
            near = np.ones(len(points), np.bool_)
            for _ in range(4):  # the row a landmark falls on, and where the camera was when it was read
                d = (points - centres[f] - (row * 0.0308)[:, None] * velocity[f]) @ turn[f]
                d -= k * recording.lens1_centre
                near = np.linalg.norm(d, axis=1) > 1.0
                d /= np.linalg.norm(d, axis=1, keepdims=True)
                raw = factory_rays(k, d, rate[f], CALIBRATION, truth)
                row = insv_selfcal.correction_basis(k, raw, CALIBRATION)[0]
            seen = np.where((raw @ axis > np.cos(np.radians(87))) & near)[0]
            rays.append(raw[seen] + rng.normal(scale=0.0002, size=(len(seen), 3)))
            frame.append(np.full(len(seen), f))
            lens.append(np.full(len(seen), k))
            point.append(seen)
    all_rays = np.concatenate(rays)
    all_rays /= np.linalg.norm(all_rays, axis=1, keepdims=True)
    sightings = Sightings(all_rays, np.concatenate(frame), np.concatenate(lens), np.concatenate(point))
    return recording, sightings, turn, centres, points


def test_invented_lens_errors_are_recovered() -> None:
    recording, sightings, turn, centres, points = _walk()
    rng = np.random.default_rng(1)
    # one sighting in twenty is of something else
    wrong = rng.random(len(sightings.rays)) < 0.05
    sightings.rays[wrong] = sightings.rays[wrong][rng.permutation(int(wrong.sum()))]
    start = np.zeros(PARAMETERS)
    start[-1] = -0.07
    solution = insv_selfcal.solve(
        recording,
        sightings,
        turn @ Rotation.from_rotvec(rng.normal(scale=0.004, size=(FRAMES, 3))).as_matrix(),
        centres + rng.normal(scale=0.02, size=centres.shape),
        points + rng.normal(scale=0.05, size=points.shape),
        start,
        iterations=40,
    )
    truth, g = _truth(), solution.parameters
    found = replace(truth, gyro_offset_s=float(g[-1]), lens1_turn=g[:3], terms=g[3:-1].reshape(2, -1))
    size = insv_selfcal.correction_difference_arcmin(CALIBRATION, truth, None)
    assert size > 8
    assert insv_selfcal.correction_difference_arcmin(CALIBRATION, truth, found) < 0.1 * size
    assert abs(found.gyro_offset_s - OFFSET_S) < 0.003
    held = insv_selfcal.solve(recording, sightings, turn, centres, points, start, hold_correction=True)
    assert np.array_equal(held.parameters, start)
    assert held.cost > solution.cost


def test_a_turn_of_the_whole_sphere_is_no_difference() -> None:
    """The map absorbs it, so two corrections apart by one are the same correction."""
    truth = _truth()
    assert insv_selfcal.correction_difference_arcmin(CALIBRATION, truth, truth) < 1e-6
    turned = replace(truth, terms=truth.terms * 0, lens1_turn=np.array([0.0, 0.0, 0.01]))
    alone = replace(turned, lens1_turn=np.zeros(3))
    assert insv_selfcal.correction_difference_arcmin(CALIBRATION, turned, alone) > 5  # only one lens turned
    assert insv_selfcal.correction_difference_arcmin(CALIBRATION, alone, None) < 1e-6


def test_matching_takes_only_clear_winners() -> None:
    rng = np.random.default_rng(2)
    b = np.abs(rng.normal(size=(5000, 128))).astype(np.float32)
    b /= np.linalg.norm(b, axis=1, keepdims=True)
    b[1] = b[0]  # two alike: nothing can be told apart from them
    a = b[[7, 0, 4321]]
    ia, ib = insv_selfcal.numpy_matcher(a, b)
    assert ia.tolist() == [0, 2]
    assert ib.tolist() == [7, 4321]
    assert len(insv_selfcal.numpy_matcher(a, b[:1])[0]) == 0


def test_frame_pairs_include_revisits_but_not_all_of_them() -> None:
    there_and_back = np.concatenate([np.arange(100.0), np.arange(100.0)[::-1]])
    pairs = insv_selfcal.frame_pairs(np.stack([there_and_back, np.zeros(200), np.zeros(200)], -1))
    assert any(i == 0 and j > 190 for i, j in pairs)  # sampled, so not one pair in particular
    assert (0, 100) not in pairs
    assert len(pairs) == len(set(pairs))
    near = sum(200 - d for d in insv_selfcal.NEIGHBOURS)
    assert 0 < len(pairs) - near <= insv_selfcal.MAX_REVISIT_PAIRS


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({}, None),
        ({"fewest_sightings_in_a_lens_part": 3}, "more detail"),
        ({"halves_difference_arcmin": 50.0}, "two halves"),
        ({"held_out_gains": [0.4, -0.1]}, "other half"),
    ],
)
def test_an_untrustworthy_solve_is_refused(change: dict[str, Any], reason: str | None) -> None:
    report = {
        "fewest_sightings_in_a_lens_part": 5000,
        "correction_size_arcmin": 16.0,
        "halves_difference_arcmin": 5.6,
        "held_out_gains": [0.4, 0.4],
    }
    said = insv_selfcal.rejection({**report, **change})
    assert said is None if reason is None else said is not None and reason in said
