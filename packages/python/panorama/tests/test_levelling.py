"""Levelling: which way is up through a moving, rolling recording, and the turn that undoes the roll."""

from __future__ import annotations

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

from panorama import levelling
from panorama.motion import STANDARD_GRAVITY, Imu


def test_a_turn_takes_the_levelled_up_to_the_cameras() -> None:
    rng = np.random.default_rng(0)
    for up in rng.normal(size=(20, 3)):
        up = up / np.linalg.norm(up)
        turn = levelling.turn_to_level(up)
        np.testing.assert_allclose(turn @ [0.0, -1.0, 0.0], up, atol=1e-12)
        np.testing.assert_allclose(turn @ turn.T, np.eye(3), atol=1e-12)
        assert np.linalg.det(turn) == pytest.approx(1.0)


def test_upside_down_is_still_a_rotation() -> None:
    turn = levelling.turn_to_level(np.array([0.0, 1.0, 0.0]))
    np.testing.assert_allclose(turn @ [0.0, -1.0, 0.0], [0.0, 1.0, 0.0], atol=1e-12)
    assert np.linalg.det(turn) == pytest.approx(1.0)


def test_up_is_followed_through_a_roll_onto_the_side() -> None:
    t = np.arange(0.0, 40.0, 1e-3)
    roll = np.radians(85) / (1 + np.exp(-(t - 20) * 3))  # upright, then on its side
    world_from_body = Rotation.from_euler("zy", np.stack([roll, 0.3 * np.sin(0.4 * t)], -1))
    stride = np.stack([0.6 * np.sin(11 * t), 1.0 * np.sin(12 * t), 0.4 * np.cos(9 * t)], -1)
    accel = world_from_body.inv().apply(stride + [0.0, -STANDARD_GRAVITY, 0.0])
    gyro = np.vstack([(world_from_body[:-1].inv() * world_from_body[1:]).as_rotvec() / 1e-3, np.zeros(3)])
    up = levelling.up_directions(Imu(t, accel, gyro))
    true = world_from_body.inv().apply([0.0, -1.0, 0.0])
    error = np.degrees(np.arccos(np.clip(np.sum(up * true, axis=1), -1, 1)))
    assert np.percentile(error, 99) < 1.5  # through the stride, the roll, and the swinging heading
    assert error.max() < 2.5
