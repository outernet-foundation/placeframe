from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class ReconstructionOptions(BaseModel):
    deterministic_seed: Optional[int] = Field(
        default=None,
        description="PRNG seed and single-threaded gate for reproducible reconstructions; None means non-deterministic.",
    )
    keyframe_min_distance_m: float = Field(
        default=1.0,
        description="Minimum VIO-translation distance (meters) between successive kept keyframes; frames closer to the last kept frame than this are dropped before feature extraction.",
    )
    sequential_window_m: float = Field(
        default=3.0,
        description="VIO-path-distance window (meters) used to enumerate same-rig sequential pairs. For each keyframe, every later keyframe whose cumulative segment-by-segment path length along the VIO trajectory is within this many metres is paired with it. Path distance — not straight-line distance — so doubling back along the trajectory (e.g. corridor return pass) walks away from earlier frames rather than landing on them. Scales the temporal match-graph backbone to actual device motion: stationary stretches shrink to almost no extra pairs, fast-motion stretches grow to cover the swept arc.",
    )
    retrieval_neighbors: int = Field(
        default=20,
        description="Top-K most-similar images (DIR cosine) paired with each image for loop closures; 0 disables retrieval.",
    )
    retrieval_min_score: float = Field(
        default=0.35,
        description="Minimum cosine similarity for retrieval candidates; drops visually-weak matches before BA.",
    )
    retrieval_max_path_distance_m: float = Field(
        default=0.0,
        description="Drop verified retrieval pairs whose two frames lie more than this many metres apart, in a straight line, on a rough path chained from consecutive frames' matches alone and scaled by the capture's own IMU. 0 disables it. For places that repeat, such as warehouse aisles, where retrieval joins look-alike places and enough of those pairs fold the map onto itself. It has to be shorter than the distance at which the place repeats and comfortably longer than the rough path's own drift (a few metres over a few hundred): 8 to 12 suits rack sections 24 m long, while 3 cuts the true links between passes. Needs a spherical capture that carries its IMU (an .insv import); any other is refused. Sequential pairs are never dropped, nor pairs the rough path cannot place.",
    )
    ransac_max_error: float = Field(
        default=2.0,
        description="Two-view RANSAC inlier threshold in pixels; lower is stricter.",
    )
    ransac_min_inlier_ratio: float = Field(
        default=0.25,
        description="Two-view RANSAC minimum inlier ratio to accept a pair's geometry.",
    )
    two_view_min_num_inliers: int = Field(
        default=30,
        description="Absolute minimum inlier count for a verified two-view geometry, applied alongside ransac_min_inlier_ratio. Raised above pycolmap's SIFT-era default of 15 to reject small false-positive clusters on repetitive structure.",
    )
    triangulation_minimum_angle: float = Field(
        default=3.0,
        description="Minimum triangulation angle in degrees; applied at creation time and again in mapper filtering.",
    )
    mapper_filter_max_reprojection_error: float = Field(
        default=2.0,
        description="Post-BA outlier reprojection threshold in pixels; points exceeding it are culled.",
    )
    bundle_adjustment_global_frames_ratio: float = Field(
        default=1.5,
        description="Frame-count growth ratio that triggers a global BA event; larger = fewer events.",
    )
    bundle_adjustment_global_function_tolerance: float = Field(
        default=1e-3,
        description="Ceres function tolerance for global BA exit; larger = earlier exit on residual plateaus.",
    )
    pose_prior_position_sigma_m: float = Field(
        default=0.05,
        description="Standard deviation in meters for the position prior covariance; consumed only by monocular captures (multi-camera captures run priors-off).",
    )
    pair_vio_em_max_rotation_disagreement_deg: float = Field(
        default=25.0,
        description="At two-view verification time, every sequential pair whose VIO poses carry rotation has its essential-matrix relative pose compared against the VIO-implied relative pose. The pair is rejected (its two-view geometry deleted from the database) when the angle between the two rotations exceeds this threshold. Sequential-only because retrieval pairs span genuine loop closures where VIO drift can disagree with the essential matrix legitimately, and intra-frame stereo is already validated by the rig constraint. 0 disables. Applied only to pairs with 7-column VIO rows (quaternion present).",
    )
    pair_vio_em_max_translation_direction_deg: float = Field(
        default=60.0,
        description="Companion to pair_vio_em_max_rotation_disagreement_deg: bounds the angle between the essential-matrix translation direction (camera-1 origin direction in camera-2) and the VIO-implied translation direction for the same camera pair. Skipped when the essential-matrix baseline is below pair_vio_em_min_baseline_m, where translation direction is ill-conditioned. 0 disables.",
    )
    pair_vio_em_min_baseline_m: float = Field(
        default=0.3,
        description="Essential-matrix-baseline floor below which the VIO-vs-essential-matrix translation-direction component is skipped. Near-co-located camera pairs (intra-rig stereo timing jitter, hover frames in slow motion) have ill-defined essential-matrix translation direction; the rotation component still applies.",
    )
    max_keypoints_per_image: int = Field(
        default=2500,
        description="Maximum ALIKED keypoints retained per image.",
    )
    held_out_frame_timestamps: Optional[list[int]] = Field(
        default=None,
        description="Frame timestamps (ms) to exclude from this reconstruction so they can later be localized as held-out queries.",
    )
    cross_rig_pair_distance_m: float = Field(
        default=0.0,
        description="Pair frames of *different* rigs whose position priors put them within this many metres, in addition to the sequential and retrieval sources. 0 disables it. Only meaningful when the rigs' priors are already in one frame -- separate captures arrive in unrelated frames, so this does nothing until something has placed them relative to each other. It exists because retrieval is the only source that crosses rigs, and it is chosen by descriptor similarity: two captures that genuinely overlap can still lose to hundreds of higher-scoring within-capture neighbours and never be paired. Proximity is a signal retrieval does not have.",
    )
    imu_refine_scale_drift: bool = Field(
        default=False,
        description="When a spherical capture's own IMU says the map's scale varies along the walk, refine the keyframes against the IMU (panorama.imu_refine) instead of only scaling the whole map by its one best factor. Off, the one factor is applied and the variation is recorded in imu_scale_variation, for a later step to correct against something better than the IMU: known rack spacing, a scan, a floor plan. On suits a site with large drift and no such reference; it has no progress reporting and can take hours on a walk that sees the same places from most of its frames.",
    )
    spherical_layout: Literal["tetrahedron", "cube", "hexring", "dodecahedron"] = Field(
        default="tetrahedron",
        description="How a spherical (equirectangular) capture is cut into the views a reconstructor can model. COLMAP's fisheye models only represent rays under 90 degrees off axis, so the sphere cannot be one camera. 'tetrahedron' is four views whose axes are 109.5 degrees apart, covering the sphere at spherical_view_fov_deg >= 141. 'hexring' is six views 60 degrees apart in yaw, tilted alternately 15 degrees up and down: it also covers the sphere at 150, but it is meant for narrower views, where keeping every view near horizontal matches a query shot level far better than a 150-degree view does, and what coverage it loses is mostly sky. 'cube' is the six cube-face directions. 'dodecahedron' is twelve views along a dodecahedron's face normals, each with five neighbours 63.4 degrees away, covering the sphere at 75 degrees: at that width a view matched at 1024 pixels resolves 13.7 pixels per degree, the angular resolution of a Zed frame, where the wider layouts manage 7 to 9. Six of its views sit near level (60 degrees apart, tilted alternately 10.8 degrees) and six steep ones at 52.6 degrees take the facades and sky; none points straight up or down. Ignored for every other kind of capture.",
    )
    spherical_view_fov_deg: float = Field(
        default=150.0,
        description="Field of view of each view rendered from a spherical capture, in degrees. Must stay under 180 (COLMAP's fisheye models cannot represent a ray 90 degrees off axis) and at or above 141 for the tetrahedron layout to cover the whole sphere; the default leaves 4.5 degrees of overlap at the worst-covered direction.",
    )
    spherical_view_size: int = Field(
        default=1600,
        description="Width and height in pixels of each view rendered from a spherical capture. The default samples a 150-degree view at about 10.7 pixels per degree, half the angular resolution of a 7680-wide equirectangular frame.",
    )
    spherical_sequential_views: Literal["all", "neighbouring", "same"] = Field(
        default="all",
        description="Which view combinations a spherical capture's sequential frame pairs expand into. Two panoramas within sequential_window_m of each other are paired view by view. 'all' crosses every view of one with every view of the other: 16 image pairs per frame pair for the tetrahedron, 36 for the hexring and cube, 144 for the dodecahedron. 'neighbouring' pairs each view with itself and with the views whose axes are nearest to it in the layout: for the tetrahedron that is every view (all four are 109.5 degrees apart, so nothing changes), for the hexring its two ring neighbours (18 pairs), for the cube the four adjacent faces (30 pairs), for the dodecahedron its five neighbours (72 pairs). 'same' pairs each view only with itself (4, 6 or 12 pairs). The narrower settings assume the camera turns by less than a view's spacing between consecutive panoramas; a sharper turn is left to retrieval, which is unaffected, as are cross-rig pairs and every non-spherical capture. On a Union Square loop the cross-view sequential pairs were three quarters of the sequential pairs and shared a tenth as many points as same-view pairs, so the narrower settings mostly remove matching work.",
    )
