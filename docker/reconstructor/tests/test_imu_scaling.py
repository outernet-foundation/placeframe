"""The visual-inertial refinement's bookkeeping: which keyframes share points, and when a refined map
is allowed to replace the one SfM built."""

from __future__ import annotations

import math

import numpy as np
from reconstructor.imu_scaling import MAX_PRIOR_DEVIATION_SIGMA, _covisible, _judge  # noqa: PLC2701 — testing the internal checks directly

SOUND_VALIDATION = {
    "keyframes": 112,
    "sync": {"residual_deg_median": 0.08},
    "free_gravity_norm_mps2": 9.85,
    "scale": 1.004,
    "scale_sigma": 0.01,
    "drift_p_value": 0.4,
}


def test_covisibility_counts_points_per_pair_of_keyframes() -> None:
    observers = {10: [0, 1], 11: [0, 1, 2], 12: [2], 13: [1, 2]}
    rows = {(int(i), int(j)): int(n) for i, j, n in _covisible(observers)}
    assert rows == {(0, 1): 2, (0, 2): 1, (1, 2): 2}


def test_no_shared_points_means_no_edges() -> None:
    assert _covisible({1: [0], 2: [3]}).shape == (0, 3)


def test_a_refinement_the_images_agree_with_is_accepted() -> None:
    assert _judge(0.81, 0.84, np.full(112, 0.8), SOUND_VALIDATION) is None


def test_a_rise_in_reprojection_error_rejects_it() -> None:
    reason = _judge(0.81, 1.2, np.full(112, 0.8), SOUND_VALIDATION)
    assert reason is not None
    assert "reprojection" in reason


def test_images_that_pull_back_to_the_drift_reject_it() -> None:
    reason = _judge(0.81, 0.82, np.full(112, MAX_PRIOR_DEVIATION_SIGMA + 1), SOUND_VALIDATION)
    assert reason is not None
    assert "support the map's own scale" in reason


def test_passing_the_imu_refit_alone_is_not_enough() -> None:
    # The refit is circular (the map was just fitted to the same IMU), so a perfect one must not
    # carry a refinement the images disagree with.
    perfect = {**SOUND_VALIDATION, "scale": 1.0, "drift_p_value": 0.99}
    assert _judge(0.81, 2.0, np.full(112, 0.5), perfect) is not None
    assert _judge(0.81, 0.82, np.full(112, 10.0), perfect) is not None


def test_a_refined_map_that_no_longer_fits_the_imu_is_rejected() -> None:
    broken = {**SOUND_VALIDATION, "sync": {"residual_deg_median": 2.0}}
    assert "no longer fits" in (_judge(0.81, 0.82, np.full(112, 0.5), broken) or "")
    off_scale = {**SOUND_VALIDATION, "scale": 1.08}
    assert "overall scale" in (_judge(0.81, 0.82, np.full(112, 0.5), off_scale) or "")


def test_the_drift_test_is_not_applied_to_the_refined_map() -> None:
    drifting = {**SOUND_VALIDATION, "drift_p_value": 1e-9}
    assert _judge(0.81, 0.82, np.full(112, 0.5), drifting) is None
    assert not math.isnan(drifting["drift_p_value"])  # the caller's report is left as it was
