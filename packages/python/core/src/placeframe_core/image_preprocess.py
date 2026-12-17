from __future__ import annotations

from io import BytesIO

from PIL import Image as PILImage
from PIL.Image import Resampling, Transpose

from .camera_config import CameraConfig, ImageOrientation

# Standardizes per-pixel scale across cameras with different resolutions, so the feature extractor's
# fixed-pixel receptive field sees comparable structure regardless of source camera.
LOCAL_FEATURE_RESIZE_SHORTER_SIDE = 1024

CanonicalIntrinsics = tuple[int, int, float, float, float, float, float, float, float, float]


def canonicalize_image(image_buffer: bytes, orientation: ImageOrientation) -> PILImage.Image:
    image = PILImage.open(BytesIO(image_buffer))
    image = _orient(image, orientation)
    new_width, new_height = _resized_dimensions(image.width, image.height)
    if (new_width, new_height) != (image.width, image.height):
        image = image.resize((new_width, new_height), Resampling.LANCZOS)
    return image.convert("RGB")


def canonical_colmap_camera(camera: CameraConfig) -> tuple[int, int, str, list[float]]:
    width, height, fx, fy, cx, cy, k1, k2, p1, p2 = _oriented_intrinsics(camera)
    new_width, new_height = _resized_dimensions(width, height)
    scale_x = new_width / width
    scale_y = new_height / height
    pinhole = [fx * scale_x, fy * scale_y, cx * scale_x, cy * scale_y]
    if not any((k1, k2, p1, p2)):
        return new_width, new_height, "PINHOLE", pinhole
    return new_width, new_height, "OPENCV", [*pinhole, k1, k2, p1, p2]


def _resized_dimensions(width: int, height: int) -> tuple[int, int]:
    scale = LOCAL_FEATURE_RESIZE_SHORTER_SIDE / min(width, height)
    return round(width * scale), round(height * scale)


def _orient(image: PILImage.Image, orientation: ImageOrientation) -> PILImage.Image:
    match orientation:
        case "TOP_LEFT":
            return image
        case "TOP_RIGHT":
            return image.transpose(Transpose.FLIP_LEFT_RIGHT)
        case "BOTTOM_RIGHT":
            return image.transpose(Transpose.ROTATE_180)
        case "BOTTOM_LEFT":
            return image.transpose(Transpose.FLIP_TOP_BOTTOM)
        case "LEFT_TOP":
            return image.transpose(Transpose.TRANSPOSE)
        case "RIGHT_TOP":
            return image.transpose(Transpose.ROTATE_270)
        case "RIGHT_BOTTOM":
            return image.transpose(Transpose.TRANSVERSE)
        case "LEFT_BOTTOM":
            return image.transpose(Transpose.ROTATE_90)


def _oriented_intrinsics(camera: CameraConfig) -> CanonicalIntrinsics:
    distortion = (camera.k1, camera.k2, camera.p1, camera.p2)
    width = camera.width
    height = camera.height

    if camera.orientation == "TOP_LEFT":
        return camera.width, camera.height, camera.fx, camera.fy, camera.cx, camera.cy, *distortion

    if camera.orientation == "TOP_RIGHT":
        return camera.width, camera.height, camera.fx, camera.fy, (width - camera.cx), camera.cy, *distortion

    if camera.orientation == "BOTTOM_RIGHT":
        return camera.width, camera.height, camera.fx, camera.fy, (width - camera.cx), (height - camera.cy), *distortion

    if camera.orientation == "BOTTOM_LEFT":
        return camera.width, camera.height, camera.fx, camera.fy, camera.cx, (height - camera.cy), *distortion

    new_width = camera.height
    new_height = camera.width

    if camera.orientation == "LEFT_TOP":
        return new_width, new_height, camera.fy, camera.fx, camera.cy, camera.cx, *distortion

    if camera.orientation == "RIGHT_TOP":
        return new_width, new_height, camera.fy, camera.fx, (height - camera.cy), camera.cx, *distortion

    if camera.orientation == "RIGHT_BOTTOM":
        return new_width, new_height, camera.fy, camera.fx, (height - camera.cy), (width - camera.cx), *distortion

    if camera.orientation == "LEFT_BOTTOM":
        return new_width, new_height, camera.fy, camera.fx, camera.cy, (width - camera.cx), *distortion

    raise ValueError(f"Unknown orientation: {camera.orientation!r}")
