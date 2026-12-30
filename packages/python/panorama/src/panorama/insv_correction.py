"""Optional corrections to the .insv stitch: rolling shutter and a fixed per-lens residual distortion.

`panorama.insv` stitches with the factory lens model as if each frame were exposed at one instant. On
an X4 two things are left over. Each sensor is read out row by row over about 30 ms, so a frame taken
while the camera turns is sheared; and each lens departs from the factory model by a fixed few to
some tens of arcminutes. Both were measured against an Insta360 Studio export of a recording, and
hold for the same camera's other recordings.

For a ray `a` that the factory model gives a raw pixel (p, q: position from the lens video's middle,
in video widths, p across and q down), the corrected ray is a + e(a) with

    e(a) = readout_s * q * (gyro x a)  +  the lens's fixed terms

on lens 0's OpenCV axes, the gyro being the camera's rate at the middle row. Stitching needs the
inverse, which a few fixed-point steps give, the terms being small and smooth.

A frame can also be turned as it is stitched (panorama.levelling), its rays being looked up where the
turn puts them on the camera, so that levelling costs no second resampling.

Off unless a correction file is passed. The fixed terms belong to one camera, not to the model line,
so the file names the factory calibration it was fitted with and any other camera's .insv is refused.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Iterator
from concurrent.futures import Future, ProcessPoolExecutor
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path
from typing import cast

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233

from .insv import (
    DualFisheye,
    Image,
    build_stitch_maps,
    lens0_share,
    lens_pairs,
    lens_pairs_in,
    read_calibration,
    read_calibration_string,
    read_frame_times,
    read_imu,
    video_timing,
)
from .motion import Imu

Floats = NDArray[np.float64]
GYRO_SMOOTHING_SAMPLES = 15  # 15 ms at 1 kHz: below the readout time, above the gyro's noise
RADIAL_POWERS = (1, 3, 5)
PLANE_POWERS = tuple((i, j) for i in range(4) for j in range(4 - i))
TERMS_PER_LENS = len(RADIAL_POWERS) + 2 * len(PLANE_POWERS)
FIXED_POINT_STEPS = 4
WEIGHT_STEP = 4  # the lenses' blend, for a turned frame, likewise
WORKER_CHUNK = 6  # frames a worker takes at once: each chunk costs a seek
FIELD_STEP = 8  # the correction is smooth: evaluated on every 8th output pixel, then interpolated


def calibration_id(path: Path) -> str:
    """A fingerprint of the .insv's factory calibration, which differs from camera to camera."""
    return hashlib.sha256(read_calibration_string(path).encode()).hexdigest()[:16]


@dataclass(frozen=True)
class StitchCorrection:
    calibration_id: str  # of the camera it was fitted for
    readout_s: float
    gyro_offset_s: (
        float  # IMU clock minus frame clock at the middle row, frames counted from the last (see frame_rates)
    )
    lens1_to_lens0: Floats  # the turn the terms were fitted with, used in place of the per-file seam fit
    lens1_turn: Floats  # small rotation vector on lens 1's rays, lens 0 axes
    terms: Floats  # 2 x TERMS_PER_LENS: radial, then along theta, then along phi

    @classmethod
    def load(cls, path: Path) -> StitchCorrection:
        record = json.loads(path.read_text())
        try:
            terms = np.asarray(record["terms"], dtype=np.float64)
            turn = np.asarray(record["lens1_to_lens0"], dtype=np.float64)
            small_turn = np.asarray(record["lens1_turn"], dtype=np.float64)
            readout_s, gyro_offset_s = float(record["readout_s"]), float(record["gyro_offset_s"])
            fitted_for = str(record["calibration_id"])
        except KeyError as missing:
            raise ValueError(f"{path} is not a stitch correction: it has no {missing}") from None
        if terms.shape != (2, TERMS_PER_LENS):
            raise ValueError(f"{path}: expected 2 x {TERMS_PER_LENS} lens terms, got {terms.shape}")
        if turn.shape != (3, 3) or not np.allclose(turn @ turn.T, np.eye(3), atol=1e-6):
            raise ValueError(f"{path}: lens1_to_lens0 is not a rotation")
        if small_turn.shape != (3,):
            raise ValueError(f"{path}: expected 3 lens1_turn values, got {small_turn.shape}")
        return cls(fitted_for, readout_s, gyro_offset_s, turn, small_turn, terms)

    def record(self) -> dict[str, object]:
        """What `load` reads back."""
        return {
            "calibration_id": self.calibration_id,
            "readout_s": self.readout_s,
            "gyro_offset_s": self.gyro_offset_s,
            "lens1_to_lens0": self.lens1_to_lens0.tolist(),
            "lens1_turn": self.lens1_turn.tolist(),
            "terms": self.terms.tolist(),
        }


def camera_rate(imu: Imu, times_s: Floats) -> Floats:
    """The gyro (rad/s, lens 0 axes) at these IMU-clock times, lightly smoothed."""
    kernel = np.ones(GYRO_SMOOTHING_SAMPLES) / GYRO_SMOOTHING_SAMPLES
    smooth = [np.convolve(imu.gyro[:, k], kernel, "same") for k in range(3)]
    return np.stack([np.interp(times_s, imu.t_s, s) for s in smooth], axis=-1)


def frame_rates(path: Path, frame_count: int, gyro_offset_s: float) -> Floats:
    """The camera's turn rate at each video frame's middle row.

    The trailer times a few more frames than the video holds, and how many varies (10 and 9 in two
    recordings). The spare entries come first: with the last entry taken as the last frame, one
    offset fits both recordings; counted from the first, the offset moves by a whole frame.
    """
    times = read_frame_times(path)
    if len(times) < frame_count:
        raise ValueError(f"{path.name}: {len(times)} frame times for {frame_count} frames")
    return camera_rate(read_imu(path), times[len(times) - frame_count :] + gyro_offset_s)


def correction_basis(lens_index: int, rays: Floats, calibration: DualFisheye) -> tuple[Floats, Floats]:
    """(q, basis) for rays on lens 0's axes seen by one lens: basis is n x 3 x TERMS_PER_LENS."""
    turn = np.eye(3) if lens_index == 0 else calibration.lens1_to_lens0
    cam = rays @ turn
    theta = np.arccos(np.clip(cam[:, 2], -1.0, 1.0))
    phi = np.arctan2(cam[:, 1], cam[:, 0])
    radius = calibration.lenses[lens_index].radius_px(theta, calibration.scale) / calibration.size
    p, q = radius * np.cos(phi), radius * np.sin(phi)
    along_theta = np.stack([np.cos(theta) * np.cos(phi), np.cos(theta) * np.sin(phi), -np.sin(theta)], 1) @ turn.T
    along_phi = np.stack([-np.sin(phi), np.cos(phi), np.zeros_like(phi)], 1) @ turn.T
    columns = [along_theta * (theta**n)[:, None] for n in RADIAL_POWERS]
    columns += [axis * (p**i * q**j)[:, None] for axis in (along_theta, along_phi) for i, j in PLANE_POWERS]
    return q, np.stack(columns, axis=-1)


def offset(
    lens_index: int, rays: Floats, rate: Floats, calibration: DualFisheye, correction: StitchCorrection
) -> Floats:
    """e(a) for each ray: what to add to a factory-model ray to get the corrected one."""
    q, basis = correction_basis(lens_index, rays, calibration)
    e = correction.readout_s * q[:, None] * np.cross(rate, rays) + basis @ correction.terms[lens_index]
    return e + np.cross(correction.lens1_turn, rays) if lens_index == 1 else e


def factory_rays(
    lens_index: int, wanted: Floats, rate: Floats, calibration: DualFisheye, correction: StitchCorrection
) -> Floats:
    """The factory-model rays whose corrected directions are `wanted`."""
    rays = wanted.copy()
    for _ in range(FIXED_POINT_STEPS):
        rays = wanted - offset(lens_index, rays, rate, calibration, correction)
        rays /= np.linalg.norm(rays, axis=1, keepdims=True)
    return rays


class CorrectedStitcher:
    """Stitches one camera's frames at one width. Unlike the plain stitch, whose sampling tables serve
    every frame, each frame here has its own: its rolling shutter depends on how the camera turned."""

    def __init__(self, calibration: DualFisheye, correction: StitchCorrection, width: int) -> None:
        self.calibration, self.correction, self.width = calibration, correction, width
        # Sampled at no less than the lens's own resolution and area-averaged down, so detail finer
        # than the output does not alias.
        self.oversample = max(1, -(-calibration.equirect_width // width))
        big, height = width * self.oversample, width * self.oversample // 2
        self._weight0 = build_stitch_maps(calibration, big).weight0
        cols, rows = np.arange(0, big + FIELD_STEP, FIELD_STEP), np.arange(0, height + FIELD_STEP, FIELD_STEP)
        lon, lat = np.meshgrid((cols + 0.5) / big * 2 * np.pi - np.pi, np.pi / 2 - (rows + 0.5) / height * np.pi)
        self._wanted = np.stack([np.cos(lat) * np.sin(lon), -np.sin(lat), np.cos(lat) * np.cos(lon)], -1).reshape(-1, 3)
        self._coarse = (len(rows), len(cols), 2)
        lon, lat = np.meshgrid(
            (np.arange(big // WEIGHT_STEP) + 0.5) * WEIGHT_STEP / big * 2 * np.pi - np.pi,
            np.pi / 2 - (np.arange(height // WEIGHT_STEP) + 0.5) * WEIGHT_STEP / height * np.pi,
        )
        self._weight_rays = np.stack([np.cos(lat) * np.sin(lon), -np.sin(lat), np.cos(lat) * np.cos(lon)], -1)
        # every output pixel's place on the coarse grid
        self._grid_x, self._grid_y = np.meshgrid(
            np.arange(big, dtype=np.float32) / FIELD_STEP, np.arange(height, dtype=np.float32) / FIELD_STEP
        )

    def _pixels(self, lens_index: int, rate: Floats, turn: Floats | None) -> NDArray[np.float32]:
        """Where each output pixel samples the lens's video, as (x, y)."""
        import cv2

        cal = self.calibration
        wanted = self._wanted if turn is None else self._wanted @ turn.T
        rays = factory_rays(lens_index, wanted, rate, cal, self.correction)
        cam = rays if lens_index == 0 else rays @ cal.lens1_to_lens0
        radius = cal.lenses[lens_index].radius_px(np.arccos(np.clip(cam[:, 2], -1.0, 1.0)), cal.scale)
        planar = np.maximum(np.hypot(cam[:, 0], cam[:, 1]), 1e-12)
        pixels = np.asarray(cal.centres[lens_index]) + (radius / planar)[:, None] * cam[:, :2]
        field = pixels.reshape(self._coarse).astype(np.float32)
        full = cv2.remap(field, self._grid_x, self._grid_y, cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        return cast("NDArray[np.float32]", full)

    def _weight(self, turn: Floats | None) -> NDArray[np.float32]:
        """Lens 0's share of each output pixel."""
        import cv2

        if turn is None:
            return self._weight0
        height, width = self._weight0.shape[:2]
        # how far off each lens's axis every coarse pixel looks: the axes are z, and z turned to lens 1
        axes = np.stack([[0.0, 0.0, 1.0], self.calibration.lens1_to_lens0[:, 2]])
        off_axis = np.degrees(np.arccos(np.clip(self._weight_rays @ (axes @ turn).T, -1.0, 1.0)))
        weight = lens0_share(off_axis[..., 0], off_axis[..., 1])
        return cast("NDArray[np.float32]", cv2.resize(weight, (width, height), interpolation=cv2.INTER_LINEAR))

    def stitch(self, rate: Floats, lens0: Image, lens1: Image, turn: Floats | None = None) -> Image:
        """One equirectangular frame (BGR), taken while the camera turned at `rate` (rad/s, lens 0 axes).

        `turn` takes a ray of the wanted frame to the camera's axes (levelling); None is no turn."""
        import cv2

        def sample(lens_index: int, image: Image) -> Image:
            # a two-channel map holds both coordinates; the second map is then empty
            pixels, no_map = self._pixels(lens_index, rate, turn), np.empty(0, dtype=np.float32)
            return cast("Image", cv2.remap(image, pixels, no_map, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT))

        weight = self._weight(turn)
        blended = cv2.blendLinear(sample(0, lens0), sample(1, lens1), weight, 1 - weight)
        if self.oversample > 1:
            blended = cv2.resize(blended, (self.width, self.width // 2), interpolation=cv2.INTER_AREA)
        return cast("Image", blended)


def _stitcher(path: Path, width: int | None, correction: StitchCorrection) -> tuple[CorrectedStitcher, Floats]:
    """The file's stitcher, and the turn rate at each of its frames."""
    if calibration_id(path) != correction.calibration_id:
        raise ValueError(
            f"{path.name} was recorded by a different camera from the one this stitch correction was fitted for"
        )
    lenses, size, scale, centres = read_calibration(path)
    fps, frame_count = video_timing(path)
    calibration = DualFisheye(lenses, size, scale, centres, correction.lens1_to_lens0, fps, frame_count, 0, None)
    rates = frame_rates(path, frame_count, correction.gyro_offset_s)
    return CorrectedStitcher(calibration, correction, width or calibration.equirect_width), rates


def corrected_frames(
    path: Path,
    correction: StitchCorrection,
    stride: int = 1,
    width: int | None = None,
    turns: Floats | None = None,
    workers: int = 1,
) -> Iterator[tuple[int, Image]]:
    """insv.equirect_frames, corrected; and turned, with one of `turns` per frame of the video."""
    if workers > 1:
        yield from corrected_frames_at(
            path, list(range(0, video_timing(path)[1], stride)), correction, width, turns, workers
        )
        return
    stitcher, rates = _stitcher(path, width, correction)
    for index, a, b in lens_pairs(path, stride):
        yield index, stitcher.stitch(rates[index], a, b, None if turns is None else turns[index])


def corrected_frames_at(
    path: Path,
    indices: list[int],
    correction: StitchCorrection,
    width: int | None = None,
    turns: Floats | None = None,
    workers: int = 1,
) -> Iterator[tuple[int, Image]]:
    """insv.equirect_frames_at, corrected; and turned, with one of `turns` per frame of the video.

    `workers` processes each decode and stitch their own frames; the frames come out in order, and
    the same, whatever the number. Each holds about 3.5 GB at a 3840 px width."""
    if workers <= 1 or len(indices) <= WORKER_CHUNK:
        stitcher, rates = _stitcher(path, width, correction)
        for index, a, b in lens_pairs_in(path, indices):
            yield index, stitcher.stitch(rates[index], a, b, None if turns is None else turns[index])
        return
    ordered = sorted(set(indices))
    chunks = [ordered[k : k + WORKER_CHUNK] for k in range(0, len(ordered), WORKER_CHUNK)]
    # spawned, not forked: the importer calls this from a thread, beside decoders that hold locks
    with ProcessPoolExecutor(
        workers, mp_context=get_context("spawn"), initializer=_start_worker, initargs=(path, width, correction, turns)
    ) as pool:
        waiting: deque[Future[list[tuple[int, Image]]]] = deque()
        remaining = iter(chunks)
        try:
            while True:
                # only a few chunks ahead of the caller, so finished frames do not pile up in memory
                while len(waiting) < workers + 2 and (chunk := next(remaining, None)) is not None:
                    waiting.append(pool.submit(_stitch_chunk, chunk))
                if not waiting:
                    return
                yield from waiting.popleft().result()
        finally:
            for future in waiting:
                future.cancel()


_worker: tuple[Path, CorrectedStitcher, Floats, Floats | None] | None = None


def _start_worker(path: Path, width: int | None, correction: StitchCorrection, turns: Floats | None) -> None:
    import cv2

    global _worker
    cv2.setNumThreads(2)
    stitcher, rates = _stitcher(path, width, correction)
    _worker = (path, stitcher, rates, turns)


def _stitch_chunk(indices: list[int]) -> list[tuple[int, Image]]:
    if _worker is None:
        raise RuntimeError("the stitching worker was not started")
    path, stitcher, rates, turns = _worker
    return [
        (index, stitcher.stitch(rates[index], a, b, None if turns is None else turns[index]))
        for index, a, b in lens_pairs_in(path, indices)
    ]
