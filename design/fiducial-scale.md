# Metric scale from AprilTags of known size

## Why

A spherical (`.insv`) map comes out of SfM in arbitrary units. Two routes set its scale from the
camera's own IMU: the post-hoc fit (`panorama.imu_scale`) and OpenVIO's trajectory as pose priors.
On Rainbow Park both agree with the Zed to under 1%. On Fosun they disagree with the Zed (-7% and
-14%) and with each other, and nothing independent says which is right. The Zed reference itself
has never been checked against a measured length.

A printed tag of known size is a ruler lying in the scene. A map that sees it says how many map
units that ruler spans, with no IMU, no second device and no assumption about the walk. Tags placed
at the **extremes** of a site measure the scale where SfM's drift has carried it furthest from the
start, so disagreement between tags measures that drift directly.

## Technique

**Detection** (`panorama.fiducials.TagDetector`). AprilTag detectors assume straight edges, which
equirectangular frames bend. Each sphere is therefore cut into 12 rectilinear views along the
dodecahedron axes, each 90° wide and sized so its centre resolves the sphere's native pixels
(2139 px for a 6720 px X5 frame). The dodecahedron covers the sphere at 75°, so a tag cut by one
view's edge is whole in a neighbouring view; per frame, the sighting nearest a view centre is kept.
Each corner becomes a unit ray in the rig frame (the reference view's camera, as the reconstructor
models the sphere), so a sighting depends on no camera model beyond the sphere's. The detector is
OpenCV's `DICT_APRILTAG_36h11` for finding and decoding tags. Corners do **not** come from OpenCV's
refinements, which are biased for measuring size: on supersampled, blurred, noisy renders its
sub-pixel mode read edges 2.0% short at 20–45 px and 0.3% short at 90–200 px, and its AprilTag
mode was off by 0.3–0.7 px per corner. Instead each edge's profile is sampled across it at 24
points, the black-to-white halfway crossing found at each, a line fitted through them, and the
corners taken where adjacent lines meet (`_refine_edges`). That reads edges within 0.03% on
average at every size, with 0.1 px RMS per corner. A Zed's rectified reference camera uses the
same finder through `PinholeTagDetector`, so one tagged site can check both devices.

**Per-tag fit** (`fit_tag`). The map's frame poses are held fixed. Each tag is fitted as a rigid
square: a 6-DoF pose plus its size in map units, by least squares on its corner rays (residuals in
pixels, soft-L1). The known size in metres then gives metres per map unit *at that tag*. One frame
cannot separate size from distance, so the scale rests on parallax between frames. A tag needs at
least 3 registered frames spanning at least 5°. Sightings more than 3 px from the fitted square
are dropped and the tag refitted; if over a quarter are dropped, the tag is refused as an ID printed
twice or a false detection. Each tag's σ adds its measured size's own error (`--size-sigma-mm`,
default 0.5 mm), which no number of sightings averages away.

**Combination** (`combine`). Each tag gives an estimate of ln(m/unit) with its standard error, and
so does each optional **measured inter-tag distance**. Their weighted mean is the map's average
scale, and a chi-square test on the scatter (p ≥ 0.01) says whether one scale fits them all. This
is now a diagnostic and the starting point for the adjustment below, not the correction: tags that
disagree are drift, which one factor cannot remove.

**Correction: tags in a final global bundle adjustment** (`panorama.tag_bundle.adjust`). After
SfM, the map is scaled to roughly metres by `combine` and re-solved once with everything in it:
- every image observation, as COLMAP's own reprojection costs (`pycolmap.cost_functions`), with
  points and frame poses free and intrinsics and rig offsets held, as in the reconstructor;
- each tag as a square with its own pose and an edge held to its measured size by a prior
  (`--size-sigma-mm`), so a size error is not treated as exact;
- each sighting's four corners as residuals in pixels of the image that measured them, over
  `--corner-sigma-px` (default 0.5), soft-L1, with sightings `fit_tag` would drop left out;
- each measured distance between tag centres as a residual over its own σ.

The gauge is one fixed frame, the map's origin (its position and gravity-aligned orientation),
not COLMAP's usual two cameras, so the scale is free for the tags to set. With tags at both ends of
a walk the solve has to stretch or shrink the map between them, which is what corrects drift; with
tags only near the start it sets the overall scale, as the old factor did. The adjustment is kept
only if the images' mean reprojection error rises by under 10% and the tags' corners sit under
2 px RMS from their squares. The report also refits each tag alone against the adjusted map (all
should come out at 1) and gives how much the map was stretched per 10-frame window.

Implementation notes: the problem is built in pyceres rather than added to COLMAP's own bundle
adjuster, because COLMAP's problem takes ownership of cost functions and frees Python ones Python
also owns, and its solve holds the GIL so Python costs deadlock Ceres's worker threads. pyceres
has no manifold for COLMAP's seven-number pose block (quaternion + translation), so each frame
quaternion is held to unit length by a stiff residual and normalised after the solve. The tag
costs are Python with finite-difference Jacobians: a few hundred blocks against millions from the
images.

**Size convention.** `size_m` is the edge of the tag's outer **black** square: the corners OpenCV
returns, not the white margin around them.

## Measured so far (synthetic)

With the old OpenCV sub-pixel corners, a 0.30 m tag passed at about 3 m gave +0.49% at 3072 px and
+0.22% at 6720 px, a bias falling as 1/edge length, with the claimed σ about 2× optimistic. With
edge-line corners:

| Test | Scale error | Claimed σ |
|---|---|---|
| 360° walk at 2048 px, 4 frames at 1 fps | +0.09% | 0.35% |
| Same walk, 27 frames with dense sampling near the tag | −0.02% | 0.16% |
| 75 random pinhole walks (2–6 m, 4–12 frames, blur, noise) | mean ≤ +0.02%, RMS 0.07–0.09% | error/σ RMS 0.9–1.2 |

So the raw σ is now honest; it is inflated by 1.2 (`SIGMA_INFLATION`) for what renders do not model.

The tag bundle adjustment on a synthetic 40-frame corridor walk (pinhole, 4000 points, 0.5 px
image noise, two 0.5 m tags at opposite ends, `test_tag_bundle.py`):

| Start | Per-tag fit alone | After the adjustment |
|---|---|---|
| Map in arbitrary units, no drift | tags agree (p = 0.67) | path length within 0.007%, frames within 3 mm |
| Same, scale drifting ±10% along the walk | tags disagree (p ≈ 1e-169) | path within 0.05%, frames within 14 mm; reprojection 8.1 → 0.58 px |
| Drifting, plus one measured tag-to-tag distance | | path within 0.01%, frames within 4 mm |

At real size, on Rainbow Park map `5239cc80` (540k points, 3.5M observations) with two virtual
tags placed consistent with the map: 45 s, reprojection 0.816 → 0.806 px, both tags refit to 1
within 0.1%, map moved under 0.03% per 10 frames, frame quaternions within 6e-7 of unit length.

This drift is not consistent with the images, so the images also pull it back; the test shows the
mechanism converges and lands in metres, not that tags fix drift the images cannot see. That needs
a real tagged walk.
On the real Rainbow Park capture with no tags (186 frames), there were zero false detections.

With a tape or laser distance between two tags, 1 cm over 30 m is 0.03%. That beats any single
tag's edge by an order of magnitude, so measured distances should carry the scale wherever they
can be taken, with tag sizes as the local check.

## Field protocol

- **Tags:** tag36h11, distinct IDs, printed on rigid flat board. Warped paper moves corners by
  millimetres, which is already a percent of a 30 cm edge. Leave a white margin of at least one
  cell (board edge ≥ 10/8 × tag size).
- **Size vs range:** edge in pixels ≈ size / distance × 1069 at X5 native. Sizing is reliable from
  about 60 px up. A 0.30 m tag is good to about 5 m and a 0.50 m tag to about 9 m. Detection gives
  up below 20 px.
- **Placement:** upright, at roughly camera height, facing the path, at the site's extremes (ends
  of the walk, far corners) and one near the start. Revisited tags also give unambiguous loop
  closures.
- **Walking past:** pass within the range above and turn the walk so the tag is seen across at
  least 20° of parallax. The importer adds frames around every tag it finds (below), so a normal
  walking pace is fine; pausing is not needed.
- **Measuring:** measure each printed tag's outer black square with a steel rule, both edges, and
  give the mean per ID (`--size ID:metres`); printers scale, so never use the nominal size.
- **Distances:** where tags see each other, laser-range or tape centre to centre (mark the
  centres) and record `A:B:metres`.

## Integration plan

**Phase 1: offline (done).** `howard-test tag-scale <reconstruction> --size 3:0.2975
--size 7:0.4012 [--size-m 0.30] [--distance 3:7:41.27] [--corner-sigma-px 0.5] [--apply]` fits
each tag alone (the diagnostic), then runs the tag bundle adjustment and writes
`data/tag_scale/<id>.json`. With `--apply` it imports the adjusted map as a copy when it passes:
new COLMAP model, point cloud and frame poses, with features and the retrieval index kept. The
single-factor copy is gone. It takes a spherical capture's stored sightings when present, and
otherwise searches the registered frames (spheres, or a pinhole rig's reference camera such as a
Zed's left). Nothing in the reconstructor changes. This is the tool for settling Fosun.

**Dense sampling at import (done).** `import-spherical` (and `reconstruct-spherical`) search
every sampled frame for tags. Around each frame with a tag, from the previous sampled frame to the
next, the video is sampled again every `--tag-dense-stride` frames (default a quarter of
`--stride`), seeking straight to those stretches. Because the placeholder path puts each frame one
keyframe spacing on, every added frame is a keyframe and reaches the map with no reconstructor
change. The frames near tags are also searched on the sphere at full resolution (an `.insv`
stitched at its native width), whatever width the capture stores, and those sightings go into
`rig0/tag_sightings.json` in the sphere's own axes; `fiducials.reframe` moves them into whichever
layout a reconstruction uses. `--no-tags` turns it off. `--target-keyframes` thins uniformly, so
it turns tag sampling off.

**Phase 2: in the reconstructor, after SfM.**
- The tag spec travels with the capture as `<rig>/tags.json`
  (`{"family", "size_m", "sizes": {id: m}, "distances": [[a, b, m, sigma]]}`), written by
  `import-spherical --tag-size … --tag-distance …`. It is a physical fact of the capture, not a
  `ReconstructionOptions` field, because options decide reuse.
- Sightings come from the capture (import-time, above); for captures with real poses (VIO priors,
  Zed), where keyframes are chosen by distance, **frames with a tag sighting must always be kept**.
- After gravity alignment, the tag bundle adjustment runs. If it passes, its map is kept and
  **wins over the IMU**. The IMU fit still runs and its
  disagreement with the tags is recorded, which builds the corpus that says when the IMU route can
  be trusted. If the tags drift, the map is not scaled by them, and that verdict is recorded.
- Metrics: `tag_count`, `tag_scale`, `tag_scale_relative_sigma`, `tag_drift_p_value`,
  `tag_scale_rejected_because`; full report in `sfm_model/tag_scale.json`.

**Phase 3: with the IMU.** The tag bundle adjustment already corrects drift between tags from
the images alone. Where tags are sparse, the IMU could carry scale between them: tags enter the
uncommitted `panorama.imu_refine` pose graph as absolute anchors:
- each tag fixes the log scale at the keyframes that saw it;
- each measured distance becomes a factor between two tag centres;
- each tag's centre is a landmark shared by every visit.

The graph's random-walk scale prior interpolates between anchors, and the refined keyframes reach
the map through the same pose-prior bundle adjustment and `_judge` acceptance as the IMU
refinement. The same graph works without an IMU: visual Sim(3) edges, the scale random walk and tag
anchors are enough.

**Earlier rejected, now built differently: tags inside BA.** This doc first rejected putting tags
into bundle adjustment, arguing that four corners among half a million points would not move the
map. That holds for the map's shape but not its scale: the image residuals say nothing about the
map's size, so even a few tag residuals set it, and scale drift exists exactly where the images
constrain scale weakly. COLMAP's own BA indeed has no size or distance residual, which is why the
tags go into a pyceres problem of our own alongside COLMAP's reprojection costs.

## Open questions

- Corner bias from print and mounting: check against a tag measured on a calibrated grid before
  relying on <0.5%.
- Whether 90° rectilinear views lose small tags near the poles (steep views): the dodecahedron
  covers them, but magnification grows off-axis.
- AprilTag false positives in other scenes: none on Rainbow Park. ID-consistency checks (a tag
  seen at two places) would catch them.
