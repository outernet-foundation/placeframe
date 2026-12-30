"""blk-eval: measure an Insta360 map's localization accuracy against a BLK360 reference.

    blk-eval import-ptx   scans/*.ptx            --out work/stations
    blk-eval render-crops work/stations          --out work/crops
    blk-eval ground-truth work/crops tests/      --out work/gt.json --fov-deg 69
    blk-eval register     data/reconstructions/<id>.tar map_images/ work/crops --gt work/gt.json --out work/reg
    howard-test localize  <id> tests/ --json  (method A; its results.json is the input below)
    blk-eval evaluate     --method-a data/localizations/<run>/results.json --gt work/gt.json \\
                          --registration work/reg --out work/report

`blk-eval demo <dir>` runs all of it on a synthetic site with known answers.
See design/blk360-reference-evaluation.md for the protocol and why each step is the way it is.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import numpy as np
import typer
from PIL import Image

from . import crops as crop_module
from . import evaluate as evaluate_module
from . import ground_truth as gt_module
from . import insta_map, register, stations, synthetic
from .correspond import extract_crops
from .features import make_matcher
from .geometry import rotation_angle_deg, sim3_from_record

app = typer.Typer(add_completion=False, no_args_is_help=True, help=__doc__)

MatcherOption = Annotated[
    str, typer.Option("--matcher", help="aliked (ALIKED+LightGlue, needs PyTorch) or sift (no GPU, for a first look)")
]


def _floats(text: str) -> tuple[float, ...]:
    return tuple(float(v) for v in text.split(",") if v.strip())


@app.command(name="import-ptx")
def import_ptx(
    ptx: Annotated[list[Path], typer.Argument(help="PTX files exported from Cyclone REGISTER 360, registered")],
    out: Annotated[Path, typer.Option("--out", help="Directory for the station files")],
) -> None:
    """Read registered BLK360 scans into one station file each."""
    out.mkdir(parents=True, exist_ok=True)
    imported: list[stations.Station] = []
    for path in ptx:
        for station in stations.read_ptx(path):
            station.save(out)
            imported.append(station)
            typer.echo(
                f"{station.name}: {len(station.points):,} returns, centre "
                f"{np.array2string(station.centre, precision=3)}, {station.angular_step_deg():.3f} deg spacing"
            )
    stations.write_index(out, stations.load_stations(out))


@app.command(name="render-crops")
def render_crops(
    stations_dir: Annotated[Path, typer.Argument(help="import-ptx's output")],
    out: Annotated[Path, typer.Option("--out", help="Directory for the crops")],
    size: Annotated[int, typer.Option(help="Crop edge in pixels")] = crop_module.DEFAULT_SIZE,
    fov_deg: Annotated[float, typer.Option(help="Crop field of view")] = crop_module.DEFAULT_FOV_DEG,
    yaws: Annotated[str, typer.Option(help="Comma-separated yaw angles, degrees")] = ",".join(
        f"{y:g}" for y in crop_module.DEFAULT_YAWS_DEG
    ),
    pitches: Annotated[str, typer.Option(help="Comma-separated pitch angles, degrees")] = ",".join(
        f"{p:g}" for p in crop_module.DEFAULT_PITCHES_DEG
    ),
) -> None:
    """Render each station's crops (colour + laser range) and a contact sheet to check them by eye."""
    out.mkdir(parents=True, exist_ok=True)
    every: list[crop_module.Crop] = []
    for station in stations.load_stations(stations_dir):
        rendered = crop_module.render_station(station, size, fov_deg, _floats(yaws), _floats(pitches))
        crop_module.save_crops(out, station.name, rendered)
        crop_module.contact_sheet(rendered, out / f"{station.name}.contact.jpg")
        valid = float(np.mean([np.isfinite(c.range).mean() for c in rendered]))
        typer.echo(f"{station.name}: {len(rendered)} crops, {valid:.0%} of pixels with a return")
        every += rendered
    crop_module.write_crop_index(out, every)


@app.command(name="ground-truth")
def ground_truth(
    crops_dir: Annotated[Path, typer.Argument(help="render-crops' output")],
    images_dir: Annotated[Path, typer.Argument(help="The test images")],
    out: Annotated[Path, typer.Option("--out", help="Ground-truth JSON to write")],
    fov_deg: Annotated[float | None, typer.Option(help="Test camera's horizontal field of view")] = None,
    focal_length: Annotated[float | None, typer.Option(help="Test camera's focal length, pixels")] = None,
    camera_json: Annotated[
        Path | None, typer.Option(help='Calibrated camera: {"model", "width", "height", "params"} as COLMAP has them')
    ] = None,
    matcher: MatcherOption = "aliked",
    ransac_threshold_px: Annotated[float, typer.Option()] = gt_module.RANSAC_THRESHOLD_PX,
) -> None:
    """Pose each test image in the BLK frame, with a precision estimate and an ok/rejected verdict."""
    images = gt_module.list_images(images_dir)
    with Image.open(images[0]) as first:
        width, height = first.size
    camera = gt_module.camera_from_intrinsics(width, height, fov_deg, focal_length, camera_json)
    chosen = make_matcher(matcher)
    typer.echo("extracting crop features...")
    crop_features = extract_crops(chosen, crop_module.load_crops(crops_dir))

    def report(done: int, total: int, name: str, record: dict[str, Any]) -> None:
        detail = (
            f"{record['num_inliers']} inliers, sigma {record['sigma_position_m'] * 1000:.1f} mm"
            if "num_inliers" in record
            else ""
        )
        typer.echo(f"[{done}/{total}] {name}: {record['status']} {detail} {record.get('reason') or ''}".rstrip())

    result = gt_module.ground_truth(chosen, crop_features, images, camera, ransac_threshold_px, report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2))
    ok = sum(1 for r in result["images"].values() if r["status"] == "ok")
    typer.echo(f"{ok} of {len(images)} test images have an accepted ground truth -> {out}")


@app.command(name="register")
def register_command(
    reconstruction: Annotated[
        Path, typer.Argument(help="The Insta360 map: a reconstruction tar or a COLMAP model dir")
    ],
    map_images_dir: Annotated[Path, typer.Argument(help="Its database images (howard-test map-images)")],
    crops_dir: Annotated[Path, typer.Argument(help="render-crops' output")],
    out: Annotated[Path, typer.Option("--out", help="Directory for registration.json and pairs.npz")],
    gt: Annotated[Path | None, typer.Option("--gt", help="Ground truth, to keep test regions out of the fit")] = None,
    coarse_name: Annotated[
        list[str] | None, typer.Option("--coarse-name", help="A station-pause map image for the coarse pass; repeat")
    ] = None,
    coarse_images: Annotated[int, typer.Option()] = register.RegistrationSettings.coarse_images,
    fine_images: Annotated[int, typer.Option()] = register.RegistrationSettings.fine_images,
    near_station_m: Annotated[float, typer.Option()] = register.RegistrationSettings.near_station_m,
    exclude_radius_m: Annotated[float, typer.Option()] = register.RegistrationSettings.exclude_radius_m,
    threshold_m: Annotated[float, typer.Option()] = register.RegistrationSettings.threshold_m,
    metric: Annotated[
        bool,
        typer.Option(
            "--metric/--not-metric",
            help="The map has metric scale (IMU-scaled): fit SE(3) and report the scale error. "
            "--not-metric fits a similarity instead",
        ),
    ] = True,
    matcher: MatcherOption = "aliked",
) -> None:
    """Fit the map-to-BLK transform from 3D-3D pairs, keeping clear of the test images."""
    settings = register.RegistrationSettings(
        coarse_images=coarse_images,
        fine_images=fine_images,
        near_station_m=near_station_m,
        exclude_radius_m=exclude_radius_m,
        threshold_m=threshold_m,
        metric=metric,
        coarse_names=coarse_name or [],
    )
    model = insta_map.read_reconstruction(reconstruction)
    images = insta_map.map_images(model)
    available = [i for i in images if insta_map.image_path(map_images_dir, i.name) is not None]
    typer.echo(f"{len(available)} of {len(images)} map images found in {map_images_dir}")
    if not available:
        raise typer.Exit(1)
    test_centres = np.zeros((0, 3))
    if gt is not None:
        records = json.loads(gt.read_text())["images"].values()
        test_centres = np.asarray([r["centre"] for r in records if r["status"] == "ok"]).reshape(-1, 3)
    chosen = make_matcher(matcher)
    typer.echo("extracting crop features...")
    crop_features = extract_crops(chosen, crop_module.load_crops(crops_dir))

    def progress(phase: str, done: int, total: int) -> None:
        if done == total or done % 10 == 0:
            typer.echo(f"{phase}: {done}/{total} map images")

    record, arrays = register.register(
        chosen,
        crop_features,
        available,
        lambda image: insta_map.load_image(map_images_dir, image),
        register.keypointer(model),
        settings,
        test_centres,
        progress,
    )
    register.save(out, record, arrays)
    typer.echo(
        f"{record['primary']}: {record[record['primary']]['inliers']} inlier pairs from {record['images_with_pairs']} "
        f"images, median residual {record[record['primary']]['residual_median_m'] * 100:.1f} cm; "
        f"similarity scale error {record['scale_error'] * 100:+.2f}% -> {out}"
    )


@app.command(name="evaluate")
def evaluate_command(
    method_a: Annotated[Path, typer.Option("--method-a", help="howard-test localize's results.json")],
    gt: Annotated[Path, typer.Option("--gt", help="ground-truth's output")],
    registration: Annotated[Path, typer.Option("--registration", help="register's output directory")],
    out: Annotated[Path, typer.Option("--out", help="Directory for report.json, CSVs and errors.png")],
    axis_convention: Annotated[
        str, typer.Option(help="Convention of method A's poses: OPENCV (sfm_model's) or UNITY")
    ] = "OPENCV",
    exclude_radius_m: Annotated[
        float, typer.Option(help="Held-out alignment: pairs from map images this close to a test image are refit out")
    ] = register.RegistrationSettings.exclude_radius_m,
    deployment_transform: Annotated[
        Path | None,
        typer.Option(help="A map-to-BLK transform from deployment-realistic anchoring (JSON: scale, R, translation)"),
    ] = None,
) -> None:
    """Score method A against the ground truth: relative error by distance and absolute after alignment."""
    poses_a = evaluate_module.read_method_a(method_a, axis_convention)
    truth, truth_records, dropped = evaluate_module.read_ground_truth(gt)
    reg, pairs = evaluate_module.load_registration(registration)
    deployment = sim3_from_record(json.loads(deployment_transform.read_text())) if deployment_transform else None
    report, per_image, relative = evaluate_module.evaluate(
        poses_a, truth, truth_records, dropped, reg, pairs, exclude_radius_m, deployment
    )
    evaluate_module.write_report(out, report, per_image, relative)
    held_out = report["absolute"]["held_out"]
    typer.echo(
        f"{report['ground_truth_accepted']} test images with ground truth ({report['ground_truth_rejected']} rejected); "
        f"A localized {held_out['localized']}"
    )
    if "translation_median_m" in held_out:
        typer.echo(
            f"held-out: median {held_out['translation_median_m'] * 100:.1f} cm / {held_out['rotation_median_deg']:.2f} deg, "
            f"recall {held_out['recall']}"
        )
    sigma = report["ground_truth_precision"]["sigma_position_median_m"]
    if sigma is not None:
        typer.echo(f"ground-truth split-half sigma: median {sigma * 1000:.1f} mm (a lower bound on its error)")
    typer.echo(f"-> {out}")


@app.command()
def demo(
    out: Annotated[Path, typer.Argument(help="Working directory for the synthetic run")],
    bend_m: Annotated[float, typer.Option(help="Height drift across the synthetic map, metres")] = 0.0,
    metric: Annotated[bool, typer.Option("--metric/--not-metric")] = False,
) -> None:
    """Every step on a synthetic site with known answers, through the same files the real run uses."""
    site = synthetic.make_site()
    (out / "ptx").mkdir(parents=True, exist_ok=True)
    for station in site.stations:
        _, rotation, centre = station.world_from_station
        local = (station.points - centre) @ rotation
        stations.write_ptx(out / "ptx" / f"{station.name}.ptx", station, local, station.colors)
    import_ptx(sorted((out / "ptx").glob("*.ptx")), out / "stations")
    render_crops(out / "stations", out / "crops", size=768)
    synthetic.write_test_images(site, out / "tests")
    ground_truth(out / "crops", out / "tests", out / "gt.json", focal_length=site.focal, matcher="sift")
    sift = make_matcher("sift")
    images = synthetic.make_map(site, out / "map_images", sift.extract, bend_m=bend_m)
    synthetic.write_method_a(site, out / "method_a.json", bend_m=bend_m)

    records = json.loads((out / "gt.json").read_text())["images"]
    test_centres = np.asarray([r["centre"] for r in records.values() if r["status"] == "ok"]).reshape(-1, 3)
    settings = register.RegistrationSettings(coarse_images=8, fine_images=40, exclude_radius_m=1.0, metric=metric)
    record, arrays = register.register(
        sift,
        extract_crops(sift, crop_module.load_crops(out / "crops")),
        images,
        lambda image: insta_map.load_image(out / "map_images", image),
        lambda image: image,
        settings,
        test_centres,
    )
    register.save(out / "registration", record, arrays)
    evaluate_command(out / "method_a.json", out / "gt.json", out / "registration", out / "report", exclude_radius_m=1.0)

    # the answers
    truth = synthetic.blk_from_map()
    fitted = sim3_from_record(record["sim3"])
    errors = [
        float(np.linalg.norm(np.asarray(r["centre"]) - site.test_poses[name][1]))
        for name, r in records.items()
        if r["status"] == "ok"
    ]
    typer.echo(
        f"truth check: ground truth within {max(errors) * 1000:.1f} mm of the true poses; similarity fit "
        f"scale {fitted[0]:.4f} (true {truth[0]:.4f}), rotation off by {rotation_angle_deg(fitted[1].T @ truth[1]):.3f} deg, "
        f"translation by {np.linalg.norm(fitted[2] - truth[2]) * 1000:.1f} mm"
    )


@app.command(name="build-map")
def build_map_command(
    job: Annotated[Path, typer.Argument(help="A Cyclone FIELD 360 job folder copied off the phone (BLK360 G1)")],
    out: Annotated[Path, typer.Option("--out", help="Directory for the map")],
) -> None:
    """Colour, level, register and merge a G1 job's setups; write stations, crops and a viewer cloud."""
    from . import blk_map

    manifest = blk_map.build(job, out)
    typer.echo(json.dumps({k: v for k, v in manifest.items() if k not in ("setups", "registration")}))


@app.command(name="localize-images")
def localize_images_command(
    map_dir: Annotated[Path, typer.Argument(help="build-map's output")],
    image_dir: Annotated[
        Path, typer.Argument(help="Images to localize; a queries.json there groups 360 views into rigs")
    ],
    run_dir: Annotated[Path, typer.Option("--run-dir", help="Where results.json and progress.json go")],
    run_id: Annotated[str, typer.Option("--run-id")],
    reconstruction_id: Annotated[str, typer.Option("--reconstruction-id", help="Recorded in results.json")],
    fov_deg: Annotated[
        float | None, typer.Option(help="Horizontal field of view, if no queries.json gives the focal length")
    ] = None,
    focal_px: Annotated[float | None, typer.Option(help="Focal length in pixels, overriding the rest")] = None,
    detail: Annotated[
        bool,
        typer.Option(
            "--detail/--no-detail",
            help="Write per-image match details (details/<index>.json) and the crop images they draw on",
        ),
    ] = False,
    grade: Annotated[
        str,
        typer.Option(
            help="localization: pose every frame passing the looser gates, marking which grade each reached; "
            "reference: pose only frames precise enough to serve as ground truth"
        ),
    ] = "localization",
) -> None:
    """Localize a folder of images against a BLK map, writing a dashboard localization run."""
    from . import rig_localize

    if grade not in rig_localize.GRADES:
        raise typer.BadParameter(f"--grade must be one of {', '.join(rig_localize.GRADES)}")
    result = rig_localize.localize_dir(
        map_dir, image_dir, run_dir, run_id, reconstruction_id, fov_deg, focal_px, detail, grade
    )
    ok = sum(1 for e in result["images"] if e["status"] == "ok")
    typer.echo(json.dumps({"run_id": run_id, "image_count": len(result["images"]), "valid_count": ok}))
