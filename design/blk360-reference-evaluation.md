# Localization accuracy of an Insta360 map, against a BLK360 reference

## Question

How accurately does Placeframe localize a camera image against a map built from an Insta360 walk
("method A")? With no RTK or motion capture, the reference is a BLK360 laser scan: the same test
image is localized against the scan, and that pose is the ground truth.

Code: `scripts/src/scripts/blk_eval/`, run as `uv run python -m scripts.blk_eval <command>`.
Tests: `scripts/tests/test_blk_eval.py`. `blk-eval demo <dir>` runs everything on a synthetic site
with known answers.

## Protocol

```
BLK360 project ──export PTX──> import-ptx ──> render-crops ──┬──> ground-truth (test images) ──┐
                                                             └──> register (Insta360 map) ─────┤
Insta360 map ──howard-test localize (test images)──> method A results.json ─────────────────> evaluate
```

1. **Capture.** BLK360 stations along the test route, every 5–8 m, so that test images can be
   taken within 2–3 m of one. The Insta360 walk for the map, then the test images, taken in a
   separate session or with a separate device.
2. **`import-ptx`.** Cyclone REGISTER 360 exports a registered project as PTX, one scan per
   station. Each one becomes a station: its returns in the BLK frame, their colours, and the
   scanner's pose. Stations are kept separate, never merged (see Crops).
3. **`render-crops`.** 24 pinhole crops per station (8 yaws × 3 pitches, 90°, 1024 px) rendered
   from the station's own returns, each pixel with a colour and a laser range. Check the contact
   sheets by eye.
4. **`ground-truth`.** Each test image matched against every crop, crop keypoints lifted to 3D,
   PnP. Each pose gets precision checks and an ok/rejected verdict.
5. **`register`.** One transform from the Insta360 map to the BLK frame, from 3D–3D pairs,
   keeping clear of the test images.
6. **`howard-test localize <map> <test images>`.** Method A, unchanged.
7. **`evaluate`.** Relative error by distance (no alignment), and absolute error after held-out,
   global and (optionally) deployment-realistic alignments.

## Design decisions

### Crops are rendered from the station's own scan

A crop is a camera at the scanner's centre. From there each direction has exactly one return, the
first surface the laser hit. So a crop rendered from its own station has no hidden surfaces showing
through gaps, and its colours (taken by the scanner from the same centre) line up with its ranges by
construction. There is no panorama-image convention to calibrate, which is the most likely way for a
pipeline that reads Leica's panorama images to go quietly wrong.

Where the scan is sparser than the crop's pixels, holes are filled with the **mean** of the
neighbours on the nearest surface. An earlier version filled each hole from a single neighbour, the
one with the nearest range. On a slanted surface that always copies from the same side, which shifts
the texture by half a scan step. With a 0.2° scan that biased ground-truth positions by up to 13 mm
on the synthetic site. The mean fill brought them to ≤ 4 mm.

### Lifting refuses what it cannot trust

`Y = C + range · ray`. The range is interpolated bilinearly at the keypoint. Keypoints are refused
when:
- the 5×5 window's range spread exceeds 3% of the range (depth edge: a one-pixel slip jumps from
  foreground to background),
- fewer than 80% of the window's pixels hold a return,
- the angle between the viewing ray and the surface normal exceeds 78° (grazing surface).

Matchers prefer corners, and corners often sit on depth edges, so these filters do real work.

### Ground truth is not the method under test

The ground truth matches against **all** crops (no retrieval), uses laser points (not a triangulated
map), and refuses rather than guesses. If the ground truth were built with method A's own pipeline,
the two would share its biases and A would look better than it is (Brachmann et al., *On the Limits
of Pseudo Ground Truth in Visual Camera Re-localisation*, ICCV 2021).

Precision checks on each pose:
- **Split-half:** split the inliers at random into two halves and solve each. Half their difference
  estimates the full solve's error. This is a **lower bound**: it sees random error but not bias
  shared by both halves. On the synthetic site it reads about 2–4× below the true error.
- **Per-station:** where two or more stations each carry ≥ 30 inliers, solve each station alone.
  Their spread exposes station-registration errors and per-station bias that the split-half check
  can't see.

Gates: ≥ 60 inliers, median reprojection ≤ 2 px, split-half σ ≤ 3 cm and ≤ 0.5°. Rejected images
are counted and reported, never scored.

What the ground truth cannot see: error in the test camera's intrinsics affects A and the ground
truth alike and cancels out of the comparison. Calibrate the test camera (`--camera-json` with
distortion).

### Registration: rigid, from separate data, scale reported

- **Rigid.** SE(3) when the map claims metric scale (IMU-scaled), with the similarity fit and its
  scale error reported alongside so the scale error shows instead of being absorbed. `--not-metric`
  makes the similarity the primary transform. The map's own poses and points are never adjusted.
- **3D–3D pairs (Option B).** A map image's keypoint matched to a crop gives a laser point `Y`.
  Snapping the same keypoint to the nearest SfM keypoint (≤ 2 px) gives the map's point `X`. Within
  each image, the matched laser points must first agree on one camera pose (PnP with the map image's
  own camera, fisheye included), which removes most wrong matches before the fit.
- **Coarse, then fine.** The coarse pass matches a sample of map images, or the station-pause images
  named with `--coarse-name`, against every crop. Once a first transform places the map, the fine
  pass takes images near a station and matches each only against crops facing the same way.
- **Fit.** RANSAC over 3-point Umeyama samples (15 cm), then Huber-weighted refits.
- **Fairness.** Pairs from map images within `--exclude-radius-m` (3 m) of any accepted test image
  are excluded from the fit.

### Evaluation

- **Relative (no alignment):** for every pair of test images A localized, two numbers:
  - **distance error**, `| ‖c_i − c_j‖_A − ‖c_i − c_j‖_GT |`. Neither camera's rotation error enters
    it; it measures the map's scale and distortion.
  - **relative-pose error**, pose j in camera i's frame. This includes camera i's rotation error
    times the distance (1° × 7 m ≈ 12 cm).

  Both are binned by distance.
- **Absolute:**
  - **held-out:** each test image scored with the registration refit without pairs within the
    radius of that image, so the fit never saw the place it is judged on.
  - **global:** the registration's own transform.
  - **deployment** (`--deployment-transform`): e.g. from AprilTags surveyed in the scan.

  Reported as median and p90 error, and recall at 5 cm/2°, 10 cm/5° and 25 cm/10°. **A's failures
  count as misses.**
- **Ground truth vs A:** the median split-half σ is reported next to A's median error, so readers can
  see how much of the measured error the ground truth itself could explain.

## Synthetic check (`blk-eval demo`)

A textured 14 × 8 m room with a pillar; two stations (0.2° scans); 8 test images within 1 m of the
stations; a 24-image "map" in a frame 2% off in scale; method A = true pose + 5 cm RMS / 0.5° noise,
one failure. With SIFT:

| Stage | Result |
|---|---|
| Lifting | median 0.5 mm error, p99 7 mm |
| Ground truth | 8/8 accepted, all within 3.6 mm of the true pose |
| Registration (similarity) | scale 0.9803 (true 0.9804), 0.018°, 2.2 mm |
| SE(3) registration | does not absorb the 2% scale error, which shows up both in the absolute errors and as relative error growing about 2% with distance |
| A, held-out | 3.3 cm median, matching the injected noise |

## Not done yet

- **E57 import.** BLK exports are often E57. That needs `pye57`, a new dependency (lock change).
  Until then, export PTX from Cyclone.
- **Real data.** The pipeline is tested only on the synthetic site. Before trusting it on a real
  site, check that the registered PTX convention matches (the importer handles both the
  matrix-registered and pre-registered conventions), and check the contact sheets.
- **Deployment-realistic alignment from tags** (detecting AprilTags in the crops and surveying them
  in the scan). For now, supply its transform.
- **Gravity-constrained registration** (4-DoF).
- **Dependencies.** `blk_eval` imports `cv2` and `pycolmap`, which `scripts` reaches only
  transitively; deptry flags them (DEP003) until they are declared in `scripts/pyproject.toml`.
