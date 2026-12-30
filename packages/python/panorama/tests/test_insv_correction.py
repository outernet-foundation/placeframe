"""The .insv stitch correction: its inverse, its agreement with the plain stitch when it corrects nothing,
the frame timing, and what it refuses. No real recording is needed."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np
import pytest

from panorama import insv, insv_correction, video
from panorama.insv_correction import CorrectedStitcher, StitchCorrection
from panorama.motion import Imu

LENS = insv.Lens(xi=1.948170, f=4619.13, k=(0.41673359, 1.16904235, -3.78381848))
SIZE = 480
CALIBRATION = insv.DualFisheye(
    lenses=(LENS, LENS),
    size=SIZE,
    scale=SIZE / 5632,
    centres=((239.0, 240.6), (241.0, 240.8)),
    lens1_to_lens0=insv.HALF_TURN.copy(),
    fps=29.97,
    frame_count=10,
    seam_matches=0,
    seam_error_arcmin=None,
)
NOTHING = StitchCorrection(
    calibration_id="camera",
    readout_s=0.0,
    gyro_offset_s=0.0,
    lens1_to_lens0=insv.HALF_TURN.copy(),
    lens1_turn=np.zeros(3),
    terms=np.zeros((2, insv_correction.TERMS_PER_LENS)),
)
STILL = np.zeros(3)


def _correction() -> StitchCorrection:
    """Of the size measured on an X4: tens of arcminutes per lens, 30.7 ms of readout."""
    terms = np.random.default_rng(0).normal(scale=0.002, size=(2, insv_correction.TERMS_PER_LENS))
    return replace(NOTHING, readout_s=0.0307, lens1_turn=np.array([-0.001, -0.004, 0.003]), terms=terms)


def _lens_images() -> tuple[insv.Image, insv.Image]:
    y, x = np.mgrid[0:SIZE, 0:SIZE]
    a = np.stack([x * 255 / SIZE, y * 255 / SIZE, 127 + 100 * np.sin(x / 25)], -1).astype(np.uint8)
    return a, a[::-1, ::-1].copy()


def _record(correction: StitchCorrection) -> dict[str, object]:
    return {
        "calibration_id": correction.calibration_id,
        "readout_s": correction.readout_s,
        "gyro_offset_s": correction.gyro_offset_s,
        "lens1_to_lens0": correction.lens1_to_lens0.tolist(),
        "lens1_turn": correction.lens1_turn.tolist(),
        "terms": correction.terms.tolist(),
    }


@pytest.mark.parametrize("lens_index", [0, 1])
def test_factory_rays_invert_the_correction(lens_index: int) -> None:
    correction, rate = _correction(), np.array([0.5, -0.8, 0.4])
    rays = np.random.default_rng(1).normal(size=(5000, 3))
    rays /= np.linalg.norm(rays, axis=1, keepdims=True)
    axis = np.array([0.0, 0.0, 1.0]) if lens_index == 0 else CALIBRATION.lens1_to_lens0[:, 2]
    wanted = rays[rays @ axis > np.cos(np.radians(95))]
    raw = insv_correction.factory_rays(lens_index, wanted, rate, CALIBRATION, correction)
    back = raw + insv_correction.offset(lens_index, raw, rate, CALIBRATION, correction)
    back /= np.linalg.norm(back, axis=1, keepdims=True)
    assert np.abs(raw - wanted).max() > 1e-3  # it does move them
    assert np.linalg.norm(back - wanted, axis=1).max() < np.radians(0.2 / 60)


def test_rolling_shutter_moves_rows_apart_and_leaves_the_middle_row() -> None:
    """Turning about the vertical, the rows above and below the middle are displaced opposite ways."""
    correction = replace(NOTHING, readout_s=0.03)
    up, down = np.array([0.0, -0.5, 1.0]), np.array([0.0, 0.5, 1.0])
    rays = np.stack([up / np.linalg.norm(up), [0.0, 0.0, 1.0], down / np.linalg.norm(down)])
    e = insv_correction.offset(0, rays, np.array([0.0, 1.0, 0.0]), CALIBRATION, correction)
    assert abs(e[1]).max() < 1e-12
    assert e[0, 0] < 0 < e[2, 0]
    assert e[0, 0] == pytest.approx(-e[2, 0])


def test_a_correction_of_nothing_is_the_plain_stitch() -> None:
    lens0, lens1 = _lens_images()
    width = CALIBRATION.equirect_width
    stitcher = CorrectedStitcher(CALIBRATION, NOTHING, width)
    assert stitcher.oversample == 1
    ours, plain = stitcher.stitch(STILL, lens0, lens1), insv.stitch(CALIBRATION, lens0, lens1, width)
    assert ours.shape == plain.shape
    assert np.percentile(np.abs(ours.astype(int) - plain.astype(int)), 99) <= 2


def test_a_turned_stitch_looks_where_the_turn_points() -> None:
    """A half turn about the vertical swaps the frame's halves; blend and all, it is the plain frame rolled."""
    lens0, lens1 = _lens_images()
    width = 4 * CALIBRATION.equirect_width  # nearer a real frame's, for the blend's coarse grid
    stitcher = CorrectedStitcher(CALIBRATION, NOTHING, width)
    plain = stitcher.stitch(STILL, lens0, lens1)
    same = stitcher.stitch(STILL, lens0, lens1, np.eye(3))
    assert np.percentile(np.abs(same.astype(int) - plain.astype(int)), 99) <= 2
    turned = stitcher.stitch(STILL, lens0, lens1, np.diag([-1.0, 1.0, -1.0]))
    rolled = np.roll(plain, width // 2, axis=1)
    assert np.percentile(np.abs(turned.astype(int) - rolled.astype(int)), 99) <= 4


def test_levelling_needs_a_correction_and_an_insv(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="can be levelled"):
        next(video.frames(tmp_path / "walk.mp4", turns=np.eye(3)[None]))


def test_a_narrower_stitch_is_averaged_down_not_subsampled() -> None:
    """One-pixel stripes on the lens must come out grey, not as a coarse alias."""
    stripes = np.zeros((SIZE, SIZE, 3), dtype=np.uint8)
    stripes[:, ::2] = 255
    width = CALIBRATION.equirect_width // 128 * 32
    stitcher = CorrectedStitcher(CALIBRATION, NOTHING, width)
    assert stitcher.oversample >= 2
    middle = np.s_[width // 4 - 8 : width // 4 + 8, width // 2 - 16 : width // 2 + 16]
    ours = stitcher.stitch(STILL, stripes, stripes)[middle]
    plain = insv.stitch(CALIBRATION, stripes, stripes, width)[middle]
    assert ours.std() < 0.6 * plain.std()
    assert cv2.mean(ours)[0] == pytest.approx(127, abs=15)


def test_frame_times_are_counted_from_the_last(monkeypatch: pytest.MonkeyPatch) -> None:
    """However many spare entries the trailer starts with, a frame gets the same turn rate."""
    t = np.arange(0.0, 3.0, 0.001)
    imu = Imu(t_s=t, accel=np.zeros((len(t), 3)), gyro=np.stack([t, 2 * t, 0 * t], -1))
    frame_times = 1.0 + np.arange(20) / 30.0
    monkeypatch.setattr(insv_correction, "read_imu", lambda _path: imu)
    found: list[np.ndarray] = []
    for spare in (0, 9, 10):
        times = np.concatenate([frame_times[0] - np.arange(spare, 0, -1) / 30.0, frame_times])
        monkeypatch.setattr(insv_correction, "read_frame_times", lambda _path, times=times: times)
        found.append(insv_correction.frame_rates(Path("x.insv"), 20, -0.07))
    assert np.allclose(found[0][:, 0], frame_times - 0.07, atol=1e-3)
    assert np.allclose(found[1], found[0])
    assert np.allclose(found[2], found[0])
    with pytest.raises(ValueError, match="30 frame times for 31 frames"):
        insv_correction.frame_rates(Path("x.insv"), 31, -0.07)


def test_a_correction_file_round_trips_and_bad_ones_are_refused(tmp_path: Path) -> None:
    correction, path = _correction(), tmp_path / "x4.json"
    path.write_text(json.dumps(_record(correction)))
    loaded = StitchCorrection.load(path)
    assert loaded.readout_s == correction.readout_s
    assert np.array_equal(loaded.terms, correction.terms)
    for change, message in (
        ({"terms": [[0.0], [0.0]]}, "lens terms"),
        ({"lens1_to_lens0": (2 * np.eye(3)).tolist()}, "not a rotation"),
        ({"lens1_turn": [0.0]}, "lens1_turn"),
    ):
        path.write_text(json.dumps({**_record(correction), **change}))
        with pytest.raises(ValueError, match=message):
            StitchCorrection.load(path)
    path.write_text("{}")
    with pytest.raises(ValueError, match="not a stitch correction"):
        StitchCorrection.load(path)


def test_another_cameras_recording_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(insv_correction, "read_calibration_string", lambda _path: "2_another_camera")
    with pytest.raises(ValueError, match="different camera"):
        next(insv_correction.corrected_frames(Path("x.insv"), NOTHING))


def test_a_correction_is_refused_for_an_ordinary_video(tmp_path: Path) -> None:
    path = tmp_path / "studio.mp4"
    path.write_bytes(b"\x00" * 64)
    with pytest.raises(ValueError, match="applies only to an Insta360"):
        next(video.frames(path, correction=NOTHING))
    with pytest.raises(ValueError, match="applies only to an Insta360"):
        next(video.frames_at(path, [0], correction=NOTHING))
