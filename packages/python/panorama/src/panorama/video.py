"""What kind of video is this, and how to get frames out of it.

Spherical video declares itself: the Google spatial-media v2 boxes `sv3d` ->
`proj` -> `prhd` + a projection box name the projection, `equi` being
equirectangular. That is read here rather than guessed from a 2:1 aspect ratio,
so an ordinary wide video is not mistaken for a panorama (and a cropped or
padded panorama is not missed).

Insta360's native .insv is the exception: it declares nothing, because it is not
a panorama yet -- two fisheye lenses, one video track each. panorama.insv stitches
it with the camera's own calibration, and inspect / frames / sample_frames below
present it as the equirectangular video it becomes, so an importer needs no
special case.

Decoding needs OpenCV (and PyAV for .insv), which are an optional extra of this
package: services that only render views from already-extracted frames need not
carry them.
"""

from __future__ import annotations

import mmap
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, cast

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233

if TYPE_CHECKING:
    from .insv_correction import StitchCorrection

# ISO base media file format container boxes worth descending into while
# looking for sv3d, which lives under the video sample entry.
_CONTAINER_BOXES = {
    b"moov",
    b"trak",
    b"mdia",
    b"minf",
    b"stbl",
    b"stsd",
    b"sv3d",
    b"proj",
    b"avc1",
    b"hev1",
    b"hvc1",
    b"encv",
    b"mp4v",
    b"av01",
}
# Visual sample entries carry a fixed 78-byte header after their box header,
# before any child boxes (sv3d among them).
_SAMPLE_ENTRY_BOXES = {b"avc1", b"hev1", b"hvc1", b"encv", b"mp4v", b"av01"}
_SAMPLE_ENTRY_HEADER = 78
_PROJECTIONS = {b"equi": "EQUIRECTANGULAR", b"cbmp": "CUBEMAP", b"mshp": "MESH"}


@dataclass(frozen=True)
class VideoInfo:
    path: Path
    width: int
    height: int
    fps: float
    frame_count: int
    projection: str | None  # None when the file declares no spherical projection

    @property
    def is_spherical(self) -> bool:
        return self.projection is not None

    @property
    def is_equirectangular(self) -> bool:
        return self.projection == "EQUIRECTANGULAR"

    @property
    def duration_s(self) -> float:
        return self.frame_count / self.fps if self.fps else 0.0


def _walk(data: memoryview, offset: int, end: int, found: list[bytes]) -> None:
    while offset + 8 <= end:
        size = struct.unpack_from(">I", data, offset)[0]
        kind = bytes(data[offset + 4 : offset + 8])
        header = 8
        if size == 1:  # 64-bit size follows the type
            if offset + 16 > end:
                return
            size = struct.unpack_from(">Q", data, offset + 8)[0]
            header = 16
        elif size == 0:  # extends to the end of the file
            size = end - offset
        if size < header or offset + size > end:
            return
        if kind in _PROJECTIONS:
            found.append(kind)
        if kind in _CONTAINER_BOXES:
            child = offset + header + (_SAMPLE_ENTRY_HEADER if kind in _SAMPLE_ENTRY_BOXES else 0)
            if kind == b"stsd":
                child += 8  # version/flags + entry count
            _walk(data, child, offset + size, found)
        offset += size


def projection_of(path: Path) -> str | None:
    """The declared spherical projection of an mp4, or None if it declares none.

    Mapped rather than read: the boxes that matter are a few hundred bytes, and
    a video file can be many gigabytes.
    """
    found: list[bytes] = []
    with open(path, "rb") as handle:
        if path.stat().st_size < 8:
            return None
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
            _walk(memoryview(mapped), 0, len(mapped), found)
    return _PROJECTIONS[found[0]] if found else None


def _insv_info(path: Path) -> VideoInfo:
    """An .insv as the equirectangular video it stitches into. Reads the trailer and the
    container header only, so it is as cheap as inspecting any other video."""
    import av

    from . import insv

    lenses, _size, scale, _centres = insv.read_calibration(path)
    width = insv.equirect_width_for(lenses[0], scale)
    with av.open(str(path)) as container:
        stream = container.streams.video[0]
        fps = float(stream.average_rate)
        frame_count = int(stream.frames)
    return VideoInfo(
        path=path, width=width, height=width // 2, fps=fps, frame_count=frame_count, projection="EQUIRECTANGULAR"
    )


def inspect(path: Path) -> VideoInfo:
    """Size, frame rate, length and declared projection. Needs the `video` extra."""
    from . import insv

    if insv.is_insv(path):
        return _insv_info(path)
    import cv2

    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise ValueError(f"could not open {path}")
    try:
        return VideoInfo(
            path=path,
            width=int(capture.get(cv2.CAP_PROP_FRAME_WIDTH)),
            height=int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT)),
            fps=float(capture.get(cv2.CAP_PROP_FPS)),
            frame_count=int(capture.get(cv2.CAP_PROP_FRAME_COUNT)),
            projection=projection_of(path),
        )
    finally:
        capture.release()


def sample_frames(path: Path, count: int, width: int | None = None) -> Iterator[NDArray[np.uint8]]:
    """Decode `count` frames spread across the video. Needs the `video` extra.

    For measuring a video rather than reconstructing from it -- how large its
    frames encode, say. Seeks instead of decoding everything, so it lands on a
    nearby keyframe rather than an exact index; that inexactness is the whole
    point of using it here, where any representative frame will do and decoding
    to the middle of a long video would not.

    `width` is a hint: an .insv is stitched straight to it, other videos come back at
    their own size for the caller to scale.
    """
    from . import insv

    if insv.is_insv(path):
        yield from insv.sample_equirect_frames(path, count, width)
        return
    import cv2

    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise ValueError(f"could not open {path}")
    try:
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        for index in range(max(1, count)):
            capture.set(cv2.CAP_PROP_POS_FRAMES, int(total * (index + 0.5) / max(1, count)))
            ok, frame = capture.read()
            if ok:
                yield cast("NDArray[np.uint8]", frame)
    finally:
        capture.release()


def _refuse_correction(path: Path, correction: StitchCorrection | None) -> None:
    if correction is not None:
        raise ValueError(f"a stitch correction applies only to an Insta360 .insv; {path.name} is not one")


def frames(
    path: Path,
    stride: int = 1,
    width: int | None = None,
    correction: StitchCorrection | None = None,
    turns: NDArray[np.float64] | None = None,
    workers: int = 1,
) -> Iterator[tuple[int, NDArray[np.uint8]]]:
    """Yield (frame index, BGR frame) for every `stride`-th frame. Needs the `video` extra.

    `width` is a hint as in `sample_frames`: stitching an .insv at the size wanted is far
    cheaper than stitching it at full resolution and scaling down. `correction` stitches an .insv
    with insv_correction's rolling-shutter and lens corrections, over `workers` processes, and with
    `turns` (panorama.levelling, one per frame of the video) also levels it.
    """
    from . import insv, insv_correction

    if insv.is_insv(path):
        if correction is None:
            if turns is not None:
                raise ValueError("levelling an .insv needs its camera's stitch correction")
            yield from insv.equirect_frames(path, stride, width)
        else:
            yield from insv_correction.corrected_frames(path, correction, stride, width, turns, workers)
        return
    _refuse_correction(path, correction)
    if turns is not None:
        raise ValueError(f"only an Insta360 .insv can be levelled; {path.name} is not one")
    import cv2

    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise ValueError(f"could not open {path}")
    try:
        index = 0
        while True:
            ok, frame = capture.read()
            if not ok:
                return
            if index % stride == 0:
                # cv2 types frames as MatLike; every decoded frame is an 8-bit array.
                yield index, cast("NDArray[np.uint8]", frame)
            index += 1
    finally:
        capture.release()


def frames_at(
    path: Path,
    indices: list[int],
    width: int | None = None,
    correction: StitchCorrection | None = None,
    turns: NDArray[np.float64] | None = None,
    workers: int = 1,
) -> Iterator[tuple[int, NDArray[np.uint8]]]:
    """Yield (frame index, BGR frame) at exactly these frames, in order. Needs the `video` extra.

    For going back to a few stretches of a video after a first pass -- the frames around a tag,
    say -- without decoding the rest. `width` is a hint and the rest are options, as in `frames`.
    """
    from . import insv, insv_correction

    if insv.is_insv(path):
        if correction is None:
            if turns is not None:
                raise ValueError("levelling an .insv needs its camera's stitch correction")
            yield from insv.equirect_frames_at(path, indices, width)
        else:
            yield from insv_correction.corrected_frames_at(path, indices, correction, width, turns, workers)
        return
    _refuse_correction(path, correction)
    if turns is not None:
        raise ValueError(f"only an Insta360 .insv can be levelled; {path.name} is not one")
    import cv2

    capture = cv2.VideoCapture(str(path))
    if not capture.isOpened():
        raise ValueError(f"could not open {path}")
    try:
        position = -1
        for index in sorted(set(indices)):
            if index <= position or index - position > insv.SEEK_GAP_FRAMES:
                capture.set(cv2.CAP_PROP_POS_FRAMES, index)
                position = index - 1
            frame: NDArray[np.uint8] | None = None
            while position < index:
                ok, read = capture.read()
                if not ok:
                    return
                frame = cast("NDArray[np.uint8]", read)
                position += 1
            if frame is not None:
                yield index, frame
    finally:
        capture.release()
