"""The visual-inertial refinement's bookkeeping: which keyframes share points, and when a refined map
is allowed to replace the one SfM built."""

from __future__ import annotations

import math
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from reconstructor import imu_scaling
from reconstructor.imu_scaling import MAX_PRIOR_DEVIATION_SIGMA, _covisible, _judge  # noqa: PLC2701 — testing the internal checks directly

SOUND_VALIDATION = {
    "keyframes": 112,
    "sync": {"residual_deg_median": 0.08},
    "free_gravity_norm_mps2": 9.85,
    "scale": 1.004,
    "scale_sigma": 0.01,
    "drift_p_value": 0.4,
    "scale_variation": 0.0,
    "walking_fraction": 0.9,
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


# --- drift: scaled and recorded, refined only when asked --------------------------------------------


def _fitted(variation: float | None, p_value: float, sync_deg: float = 0.04) -> dict[str, Any]:
    return {
        "keyframes": 209,
        "sync": {"residual_deg_median": sync_deg},
        "free_gravity_norm_mps2": 9.81,
        "scale": 2.0,
        "scale_sigma": 0.005,
        "drift_p_value": p_value,
        "scale_variation": variation,
        "walking_fraction": 0.9,
        "windows": [],
    }


class _Map:
    def __init__(self) -> None:
        self.scaled = 0

    def transform(self, _sim3: object) -> None:
        self.scaled += 1


def _returning(value: Any) -> Callable[..., Any]:
    def call(*_args: object) -> Any:
        return value

    return call


def _run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    report: dict[str, Any],
    *,
    refine: bool,
    refined: _Map | None = None,
) -> tuple[_Map, Any, Any, list[bool]]:
    (tmp_path / "rig0").mkdir()
    (tmp_path / "rig0" / imu_scaling.MOTION_MEMBER).touch()
    calls: list[bool] = []

    def refinement(*_args: object) -> tuple[_Map | None, dict[str, Any]]:
        calls.append(True)
        return refined, {"rejected_because": None if refined else "the images disagree"}

    monkeypatch.setattr(imu_scaling, "read_motion", _returning(SimpleNamespace(imu=None)))
    monkeypatch.setattr(imu_scaling, "_keyframes", _returning(None))
    monkeypatch.setattr(imu_scaling.imu_scale, "fit", _returning((report, {"scale": 2.0, "R": np.eye(3).tolist()})))
    monkeypatch.setattr(imu_scaling, "_refine", refinement)
    monkeypatch.setattr(imu_scaling, "_write_report", _returning(None))
    monkeypatch.setattr(imu_scaling, "_sim3d", _returning(None))
    monkeypatch.setitem(report["sync"], "offset_s", 0.0)
    built, metrics = _Map(), SimpleNamespace(metrics=SimpleNamespace())
    registered: Any = [("rig0", 0, None)]
    kept = imu_scaling.scale_from_imu(
        built,  # pyright: ignore[reportArgumentType] — a stand-in for the map
        registered,
        tmp_path,
        tmp_path,
        metrics,  # pyright: ignore[reportArgumentType] — likewise
        refine_drift=refine,
    )
    return built, kept, metrics.metrics, calls


def test_a_drifting_map_gets_the_one_scale_and_says_how_far_it_varies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    built, kept, m, calls = _run(monkeypatch, tmp_path, _fitted(0.027, 1e-9), refine=False)
    assert (kept is built, built.scaled, calls) == (True, 1, [])
    assert m.imu_scale_applied is True
    assert m.imu_scale_rejected_because is None
    assert m.imu_scale_variation == pytest.approx(0.027)


def test_an_unsound_imu_fit_still_leaves_the_map_unscaled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    built, _kept, m, calls = _run(monkeypatch, tmp_path, _fitted(0.0, 1e-9, sync_deg=8.5), refine=True)
    assert (built.scaled, calls, m.imu_scale_applied) == (0, [], False)
    assert "syncs" in m.imu_scale_rejected_because


def test_refinement_runs_only_when_asked_and_only_on_drift(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    better = _Map()
    built, kept, m, calls = _run(monkeypatch, tmp_path, _fitted(0.1, 1e-9), refine=True, refined=better)
    assert (kept is better, built.scaled, calls, m.imu_scale_applied) == (True, 0, [True], True)


def test_a_steady_map_is_never_refined(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    built, _kept, _m, calls = _run(monkeypatch, tmp_path, _fitted(0.0, 0.4), refine=True)
    assert (built.scaled, calls) == (1, [])


def test_a_refused_refinement_falls_back_to_the_one_scale(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    built, kept, m, calls = _run(monkeypatch, tmp_path, _fitted(0.03, 1e-9), refine=True)
    assert (kept is built, built.scaled, calls, m.imu_scale_applied) == (True, 1, [True], True)


def test_a_map_that_varies_too_much_is_left_unscaled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    built, kept, m, calls = _run(monkeypatch, tmp_path, _fitted(0.1, 1e-9), refine=False)
    assert (kept is built, built.scaled, calls, m.imu_scale_applied) == (True, 0, [], False)
    assert "varies by 10.0%" in m.imu_scale_rejected_because
    assert m.imu_scale_variation == pytest.approx(0.1)


def test_one_window_has_no_variation_and_still_scales(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    built, _kept, m, _calls = _run(monkeypatch, tmp_path, _fitted(None, math.nan), refine=False)
    assert (built.scaled, m.imu_scale_variation, m.imu_scale_drift_p_value) == (1, None, None)
