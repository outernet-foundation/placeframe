from enum import Enum

from pydantic import BaseModel

from .camera_config import CameraConfig
from .transform import Transform


# Localizer hyperparameters. The localizer falls back to these when callers omit the values, and
# fit_calibration passes them explicitly to api.localize_image and persists them on each
# localization_evaluations row. The (reconstruction_id, frame_timestamp, retrieval_top_k,
# ransac_threshold, pipeline_version) cache key in localization_evaluations relies on caller and
# fallback agreeing, so both sides must read these constants from one source.
RETRIEVAL_TOP_K_DEFAULT = 12
RANSAC_THRESHOLD_DEFAULT = 8.0


class DiagnosticLevel(str, Enum):
    NONE = "none"
    SUMMARY = "summary"
    FULL = "full"


class LocalizationMetrics(BaseModel):
    inlier_ratio: float
    reprojection_error_median: float
    num_inliers: int
    num_correspondences: int
    num_matches: int
    inlier_coverage: float
    confidence_tight: float
    confidence_loose: float
    confidence_is_calibrated: bool
    hypothesis_count: int | None = None
    hypothesis_probability: float | None = None
    measurement_covariance: list[list[float]] | None = None
    pnp_covariance: list[list[float]] | None = None
    pipeline_version: str


class CalibrationEstimate(BaseModel):
    camera_config: CameraConfig
    head_from_camera_pose: Transform
    held_out_residual: float | None = None
    sample_count: int = 0
