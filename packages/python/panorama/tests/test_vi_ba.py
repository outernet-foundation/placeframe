import numpy as np
import pytest
from panorama import vi_ba
from panorama.imu_scale import GRAVITY
from panorama.motion import Imu
from scipy.spatial.transform import Rotation

RATE_HZ = 1000.0
OMEGA_BODY = np.array([0.3, -0.5, 0.2])  # rad/s, constant in the body frame
GRAVITY_W = np.array([0.0, GRAVITY, 0.0])


def _position(t: np.ndarray) -> np.ndarray:
    return np.stack([np.sin(t), 0.1 * t**2, np.cos(2 * t)], axis=-1)


def _acceleration(t: np.ndarray) -> np.ndarray:
    return np.stack([-np.sin(t), 0.2 * np.ones_like(t), -4 * np.cos(2 * t)], axis=-1)


def _velocity(t: float) -> np.ndarray:
    return np.array([np.cos(t), 0.2 * t, -2 * np.sin(2 * t)])


def _world_from_body(t: np.ndarray | float) -> Rotation:
    return Rotation.from_rotvec(np.outer(np.atleast_1d(t), OMEGA_BODY))


def _imu(duration: float, gyro_bias: np.ndarray, accel_bias: np.ndarray) -> Imu:
    t = np.arange(0.0, duration, 1.0 / RATE_HZ)
    # Sample k is held over [t_k, t_k+1): give it the mid-interval values, so holding is exact to second order.
    mid = t + 0.5 / RATE_HZ
    accel = _world_from_body(mid).inv().apply(_acceleration(mid) - GRAVITY_W)
    gyro = np.tile(OMEGA_BODY, (len(t), 1))
    return Imu(t_s=t, accel=accel + accel_bias, gyro=gyro + gyro_bias)


def _pose(t: float) -> np.ndarray:
    """A COLMAP pose block (rig_from_world quaternion xyzw, translation) with the IMU at the rig."""
    rig_from_world = _world_from_body(t)[0].inv()
    return np.concatenate([rig_from_world.as_quat(), -rig_from_world.apply(_position(np.array([t])))[0]])


def _state(t: float, gyro_bias: np.ndarray, accel_bias: np.ndarray) -> np.ndarray:
    return np.concatenate([_velocity(t), gyro_bias, accel_bias])


@pytest.mark.parametrize(("t0", "t1"), [(0.2, 0.7), (1.0, 2.0)])
def test_true_states_satisfy_the_imu_factor(t0: float, t1: float) -> None:
    gyro_bias, accel_bias = np.array([0.01, -0.02, 0.005]), np.array([0.1, -0.05, 0.2])
    imu = _imu(3.0, gyro_bias, accel_bias)
    pre = vi_ba.preintegrate(imu, t0, t1, gyro_bias, accel_bias)
    errors = vi_ba.imu_errors(
        pre,
        np.eye(3),
        _pose(t0),
        _state(t0, gyro_bias, accel_bias),
        _pose(t1),
        _state(t1, gyro_bias, accel_bias),
        np.array([0.0, 1.0, 0.0]),
        1.0,
    )
    assert np.degrees(np.linalg.norm(errors[0:3])) < 0.01
    assert np.linalg.norm(errors[3:6]) < 2e-3
    assert np.linalg.norm(errors[6:9]) < 1e-3


def test_bias_jacobians_correct_a_wrong_linearisation_point() -> None:
    gyro_bias, accel_bias = np.array([0.01, -0.02, 0.005]), np.array([0.1, -0.05, 0.2])
    imu = _imu(2.0, gyro_bias, accel_bias)
    # Integrated with zero biases; the true biases enter through the first-order corrections.
    pre = vi_ba.preintegrate(imu, 0.5, 1.0, np.zeros(3), np.zeros(3))
    args = (np.eye(3), _pose(0.5), _state(0.5, gyro_bias, accel_bias), _pose(1.0), _state(1.0, gyro_bias, accel_bias))
    corrected = vi_ba.imu_errors(pre, *args, np.array([0.0, 1.0, 0.0]), 1.0)
    zero = np.concatenate([_velocity(0.5), np.zeros(6)])
    uncorrected = vi_ba.imu_errors(pre, args[0], args[1], zero, args[3], zero, np.array([0.0, 1.0, 0.0]), 1.0)
    assert np.linalg.norm(corrected) < 0.1 * np.linalg.norm(uncorrected)
    assert np.linalg.norm(corrected[6:9]) < 2e-3


def test_scale_shows_in_the_position_error() -> None:
    imu = _imu(2.0, np.zeros(3), np.zeros(3))
    pre = vi_ba.preintegrate(imu, 0.5, 1.5, np.zeros(3), np.zeros(3))
    args = (
        np.eye(3),
        _pose(0.5),
        _state(0.5, np.zeros(3), np.zeros(3)),
        _pose(1.5),
        _state(1.5, np.zeros(3), np.zeros(3)),
    )
    good = vi_ba.imu_errors(pre, *args, np.array([0.0, 1.0, 0.0]), 1.0)
    # The map 5% short: its positions need scale 1/0.95 to be metres; read at scale 1 they are off.
    short = (args[0], args[1].copy(), args[2], args[3].copy(), args[4])
    short[1][4:] *= 0.95
    short[3][4:] *= 0.95
    off = vi_ba.imu_errors(pre, *short, np.array([0.0, 1.0, 0.0]), 1.0)
    fixed = vi_ba.imu_errors(pre, *short, np.array([0.0, 1.0, 0.0]), 1 / 0.95)
    assert np.linalg.norm(off[6:9]) > 20 * np.linalg.norm(good[6:9])
    assert np.linalg.norm(fixed[6:9]) < 2 * np.linalg.norm(good[6:9]) + 1e-4


def test_covariance_is_positive_definite_and_grows() -> None:
    imu = _imu(2.0, np.zeros(3), np.zeros(3))
    short = vi_ba.preintegrate(imu, 0.5, 0.6, np.zeros(3), np.zeros(3)).covariance
    long = vi_ba.preintegrate(imu, 0.5, 1.5, np.zeros(3), np.zeros(3)).covariance
    assert np.all(np.linalg.eigvalsh(short) > 0)
    assert np.trace(long) > np.trace(short)
