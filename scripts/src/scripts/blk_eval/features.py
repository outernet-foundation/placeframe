"""Keypoints and matches between two images, from one of two matchers.

`aliked` is the localizer's own pair, ALIKED with LightGlue, from the neural-networks package; it
copes with the gap between the BLK360's HDR colour and a phone or Insta360 frame far better than
anything hand-made. It needs PyTorch in the workspace venv (`uv sync --all-packages --extra cuda`).
`sift` is OpenCV's SIFT with a ratio test: no GPU and no models, which is what the tests and a
first look at an import need.

Keypoints come back in COLMAP's pixel convention, where the centre of the top-left pixel is
(0.5, 0.5), so they can go straight into a pycolmap camera and into `crops.lift`.
"""

from __future__ import annotations

from contextlib import redirect_stdout
from dataclasses import dataclass
from importlib import import_module
from io import StringIO
from typing import Any, Protocol, cast

import cv2
import numpy as np
from numpy.typing import NDArray  # noqa: TID251 -- keypoint sets of varying length

SIFT_RATIO = 0.8
SIFT_FEATURES = 8000
ALIKED_KEYPOINTS = 4096


@dataclass(frozen=True)
class Features:
    keypoints: NDArray[np.float64]  # (N, 2), COLMAP pixel convention
    descriptors: Any  # matcher-specific
    size: tuple[int, int]  # (height, width)


class Matcher(Protocol):
    name: str

    def extract(self, image: NDArray[np.uint8]) -> Features: ...

    def match(self, a: Features, b: Features) -> tuple[NDArray[np.intp], NDArray[np.intp]]: ...


class SiftMatcher:
    name = "sift"

    def __init__(self, max_features: int = SIFT_FEATURES) -> None:
        self._sift = cv2.SIFT_create(nfeatures=max_features)  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType]
        self._matcher = cv2.BFMatcher(cv2.NORM_L2)

    def extract(self, image: NDArray[np.uint8]) -> Features:
        grey = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY) if image.ndim == 3 else image
        keypoints, descriptors = cast(
            "tuple[Any, Any]",
            self._sift.detectAndCompute(grey, None),  # pyright: ignore[reportUnknownMemberType]
        )
        points = np.asarray([k.pt for k in keypoints], dtype=np.float64).reshape(-1, 2) + 0.5
        return Features(points, descriptors, (int(image.shape[0]), int(image.shape[1])))

    def match(self, a: Features, b: Features) -> tuple[NDArray[np.intp], NDArray[np.intp]]:
        if a.descriptors is None or b.descriptors is None or len(a.keypoints) < 2 or len(b.keypoints) < 2:
            return np.zeros(0, dtype=np.intp), np.zeros(0, dtype=np.intp)
        pairs = cast("list[Any]", self._matcher.knnMatch(a.descriptors, b.descriptors, k=2))  # pyright: ignore[reportUnknownMemberType]
        ia: list[int] = []
        ib: list[int] = []
        for pair in pairs:
            if len(pair) == 2 and pair[0].distance < SIFT_RATIO * pair[1].distance:
                ia.append(int(pair[0].queryIdx))
                ib.append(int(pair[0].trainIdx))
        return np.asarray(ia, dtype=np.intp), np.asarray(ib, dtype=np.intp)


class AlikedLightGlueMatcher:
    name = "aliked"

    def __init__(self, max_keypoints: int = ALIKED_KEYPOINTS) -> None:
        # Imported by name: scripts does not depend on neural-networks' torch extras, and only this
        # matcher needs them. Without them the error below says what to sync.
        try:
            torch = import_module("torch")
            models = import_module("neural_networks.models")
            self._lightglue = import_module("core.lightglue")
        except ImportError as error:
            raise RuntimeError(
                "the aliked matcher needs PyTorch in the workspace venv: "
                "`uv sync --all-packages --extra cuda` (or cpu), or use --matcher sift"
            ) from error
        self._torch = torch
        self._device = "cuda" if torch.cuda.is_available() else "cpu"
        self._aliked = models.load_aliked(max_num_keypoints=max_keypoints, device=self._device)
        self._model = models.load_lightglue(self._device)

    def extract(self, image: NDArray[np.uint8]) -> Features:
        torch = self._torch
        with torch.inference_mode():
            tensor = torch.from_numpy(np.ascontiguousarray(image)).float().permute(2, 0, 1).div(255.0)
            output = self._aliked({"image": tensor.unsqueeze(0).to(self._device)})
        keypoints = output["keypoints"][0]
        descriptors = output["descriptors"][0]
        points = keypoints.cpu().numpy().astype(np.float64) + 0.5
        return Features(points, (keypoints, descriptors), (int(image.shape[0]), int(image.shape[1])))

    def match(self, a: Features, b: Features) -> tuple[NDArray[np.intp], NDArray[np.intp]]:
        if len(a.keypoints) == 0 or len(b.keypoints) == 0:
            return np.zeros(0, dtype=np.intp), np.zeros(0, dtype=np.intp)
        lightglue = self._lightglue
        # it prints a progress line per batch, and here every pair is a batch of one
        with redirect_stdout(StringIO()):
            indices = lightglue.lightglue_match_tensors(
                self._model,
                [("a", "b")],
                lightglue.Keypoints({"a": a.descriptors[0], "b": b.descriptors[0]}),
                lightglue.Descriptors({"a": a.descriptors[1], "b": b.descriptors[1]}),
                {"a": a.size, "b": b.size},
                1,
                self._device,
            )
        ia, ib = indices[("a", "b")]
        return np.asarray(ia, dtype=np.intp), np.asarray(ib, dtype=np.intp)


def make_matcher(name: str) -> Matcher:
    if name == "sift":
        return SiftMatcher()
    if name == "aliked":
        return AlikedLightGlueMatcher()
    raise ValueError(f"unknown matcher {name!r}; choose sift or aliked")
