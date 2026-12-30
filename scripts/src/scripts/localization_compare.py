"""Compare two localization runs of the same images, one taken as the reference.

The runs may be against different maps, whose frames differ by a similarity. That transform comes,
in order of preference, from:

  1. the maps being the same reconstruction (identity);
  2. a stored alignment linking the two maps (data/alignments/*.json): a "sim3" record
     (p_target = scale * R @ p_source + t, in either direction), or an align-page placement that
     names both maps (each map lands at yaw(scale * p) + translation in a shared frame);
  2b. two stored alignments chained through a common map (e.g. both registered to one BLK scan);
  3. a robust Sim(3) fitted to the paired camera centres (trimmed Umeyama).

Only 1 and 2 leave a map's own scale or placement error visible; a fit absorbs both, so it
measures consistency, not accuracy. The result says which was used.

Errors per image, both poses in the reference map's frame: position = distance between camera
centres; rotation = angle of R_ref^T @ R_run (poses as world_from_camera).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 -- variable-length point sets, not worth shape-branding
from scipy.spatial.transform import Rotation

Floats = NDArray[np.float64]


@dataclass
class Similarity:
    """p_reference = scale * rotation @ p_run + translation."""

    scale: float
    rotation: Floats
    translation: Floats
    source: dict[str, Any]

    def inverse(self) -> Similarity:
        r = self.rotation.T
        return Similarity(1 / self.scale, r, -r @ self.translation / self.scale, self.source)

    def then(self, other: Similarity) -> Similarity:
        """Apply self, then other."""
        return Similarity(
            other.scale * self.scale,
            other.rotation @ self.rotation,
            other.scale * other.rotation @ self.translation + other.translation,
            self.source,
        )


def _yaw(deg: float) -> Floats:
    # The align page's convention: rotation about the map's vertical (y) axis.
    return Rotation.from_euler("y", deg, degrees=True).as_matrix()


def _placement(entry: dict[str, Any]) -> Similarity:
    """A map's placement in an alignment's shared frame: p -> yaw(scale * p) + translation."""
    return Similarity(
        float(entry.get("scale", 1.0)),
        _yaw(float(entry.get("yaw_deg", 0.0))),
        np.array(entry.get("translation", [0, 0, 0]), float),
        {},
    )


def stored_alignment(alignments: list[dict[str, Any]], run_map: str, reference_map: str) -> Similarity | None:
    """The newest stored alignment that takes run_map's frame to reference_map's."""
    for a in sorted(alignments, key=lambda a: a.get("created_at") or "", reverse=True):
        source = {"kind": "stored", "alignment_id": a.get("id"), "name": a.get("name"), "alignment_kind": a.get("kind")}
        if a.get("kind") == "sim3":
            s = Similarity(float(a["scale"]), np.array(a["rotation"], float), np.array(a["translation"], float), source)
            if a.get("source_id") == run_map and a.get("target_id") == reference_map:
                return s
            if a.get("source_id") == reference_map and a.get("target_id") == run_map:
                return s.inverse()
            continue
        maps = {m.get("reconstruction_id"): m for m in a.get("maps", [])}
        if run_map in maps and reference_map in maps:
            to_shared = _placement(maps[run_map])
            from_shared = _placement(maps[reference_map]).inverse()
            combined = to_shared.then(from_shared)
            combined.source = source
            return combined
    return None


def chained_alignment(alignments: list[dict[str, Any]], run_map: str, reference_map: str) -> Similarity | None:
    """run_map -> shared map -> reference_map, through two stored alignments to a common map
    (e.g. two maps each registered to the same BLK scan)."""
    linked: set[str] = set()
    for a in alignments:
        if a.get("kind") == "sim3":
            linked.update(str(a.get(k)) for k in ("source_id", "target_id"))
        else:
            linked.update(str(m.get("reconstruction_id")) for m in a.get("maps", []))
    for shared in sorted(linked - {run_map, reference_map, "None"}):
        first = stored_alignment(alignments, run_map, shared)
        second = stored_alignment(alignments, reference_map, shared)
        if first is None or second is None:
            continue
        combined = first.then(second.inverse())
        combined.source = {"kind": "chained", "via_map": shared, "steps": [first.source, second.source]}
        return combined
    return None


def fit_similarity(run: Floats, reference: Floats) -> tuple[Similarity, NDArray[np.bool_], float]:
    """Trimmed Umeyama: refit on points within 3x the median residual (and 2 cm), three rounds."""
    keep = np.ones(len(run), bool)
    sim = None
    residual = np.zeros(len(run))
    for _ in range(4):
        a, b = run[keep], reference[keep]
        ma, mb = a.mean(0), b.mean(0)
        da, db = a - ma, b - mb
        u, d, vt = np.linalg.svd(db.T @ da / len(a))
        s_fix = np.diag([1.0, 1.0, np.sign(np.linalg.det(u @ vt))])
        rotation = u @ s_fix @ vt
        scale = float(np.trace(np.diag(d) @ s_fix) / (da**2).sum(1).mean())
        translation = mb - scale * rotation @ ma
        sim = Similarity(scale, rotation, translation, {})
        residual = np.linalg.norm(run @ (scale * rotation).T + translation - reference, axis=1)
        keep = residual <= max(3 * float(np.median(residual)), 0.02)
    assert sim is not None
    return sim, keep, float(np.sqrt(np.mean(residual[keep] ** 2)))


def _pose(entry: dict[str, Any], reference_grade_only: bool = False) -> tuple[Floats, Floats] | None:
    if entry.get("status") != "ok" or not entry.get("position") or not entry.get("quaternion_xyzw"):
        return None
    # Only BLK runs grade their poses; an entry without a grade passed whatever its run required.
    if reference_grade_only and entry.get("grade") == "localization":
        return None
    p = entry["position"]
    return np.array([p["x"], p["y"], p["z"]], float), Rotation.from_quat(entry["quaternion_xyzw"]).as_matrix()


def _stats(t: Floats, r: Floats) -> dict[str, Any]:
    if len(t) == 0:
        return {"count": 0}
    return {
        "count": len(t),
        "t_median_m": float(np.median(t)),
        "t_p90_m": float(np.percentile(t, 90)),
        "t_max_m": float(t.max()),
        "r_median_deg": float(np.median(r)),
        "r_p90_deg": float(np.percentile(r, 90)),
        "r_max_deg": float(r.max()),
        "within_5cm_1deg": float(np.mean((t < 0.05) & (r < 1))),
        "within_30cm_5deg": float(np.mean((t < 0.30) & (r < 5))),
    }


def compare(
    reference: dict[str, Any],
    run: dict[str, Any],
    alignments: list[dict[str, Any]],
    force_fit: bool = False,
    reference_grade_only: bool = False,
) -> dict[str, Any]:
    """Per-image errors of run against reference. reference_grade_only drops the reference's
    localization-grade poses, so only poses precise enough to be ground truth are scored against."""
    ref_by_name = {e["filename"]: e for e in reference["images"]}
    run_by_name = {e["filename"]: e for e in run["images"]}
    names = sorted(set(ref_by_name) & set(run_by_name))
    if not names:
        raise ValueError("The two runs share no image filenames; a comparison needs the same image set")
    both = [(n, _pose(ref_by_name[n], reference_grade_only), _pose(run_by_name[n])) for n in names]
    posed = [(n, a, b) for n, a, b in both if a is not None and b is not None]

    ref_map, run_map = reference.get("reconstruction_id"), run.get("reconstruction_id")
    alignment: Similarity | None = None
    fitted_info: dict[str, Any] = {}
    if not force_fit:
        if ref_map == run_map:
            alignment = Similarity(1.0, np.eye(3), np.zeros(3), {"kind": "same map"})
        else:
            alignment = stored_alignment(alignments, str(run_map), str(ref_map))
            if alignment is None:
                alignment = chained_alignment(alignments, str(run_map), str(ref_map))
    if alignment is None:
        if len(posed) < 3:
            raise ValueError(
                f"Only {len(posed)} images are posed in both runs; at least 3 are needed to fit an alignment"
            )
        run_c = np.array([b[0] for _, _, b in posed])
        ref_c = np.array([a[0] for _, a, _ in posed])
        alignment, keep, rms = fit_similarity(run_c, ref_c)
        alignment.source = {"kind": "fitted"}
        fitted_info = {"fit_inliers": int(keep.sum()), "fit_pairs": len(posed), "fit_rms_m": rms}

    rows: list[dict[str, Any]] = []
    t_err, r_err, xyz = [], [], []
    for name, ref_pose, run_pose in both:
        row: dict[str, Any] = {
            "filename": name,
            "reference_index": ref_by_name[name].get("index"),
            "run_index": run_by_name[name].get("index"),
            "reference_ok": ref_pose is not None,
            "run_ok": run_pose is not None,
        }
        if ref_pose is not None and run_pose is not None:
            centre = alignment.scale * alignment.rotation @ run_pose[0] + alignment.translation
            rotation = alignment.rotation @ run_pose[1]
            delta = centre - ref_pose[0]
            angle = float(np.degrees(np.arccos(np.clip((np.trace(ref_pose[1].T @ rotation) - 1) / 2, -1, 1))))
            row |= {"err_t_m": float(np.linalg.norm(delta)), "err_xyz_m": delta.tolist(), "err_r_deg": angle}
            t_err.append(row["err_t_m"])
            r_err.append(angle)
            xyz.append(delta)
        rows.append(row)
    t, r = np.array(t_err), np.array(r_err)
    summary = {
        "shared_images": len(names),
        "reference_only_images": len(set(ref_by_name) - set(run_by_name)),
        "run_only_images": len(set(run_by_name) - set(ref_by_name)),
        "reference_posed": sum(1 for _, a, _ in both if a is not None),
        "run_posed": sum(1 for _, _, b in both if b is not None),
        "run_posed_where_reference_posed": sum(1 for _, a, b in both if a is not None and b is not None),
        **_stats(t, r),
        "mean_offset_m": np.mean(xyz, 0).tolist() if xyz else None,
    }
    return {
        "alignment": {
            **alignment.source,
            "scale": alignment.scale,
            "rotation": alignment.rotation.tolist(),
            "translation": alignment.translation.tolist(),
            **fitted_info,
        },
        "summary": summary,
        "rows": rows,
    }


def read_alignments(directory: Path) -> list[dict[str, Any]]:
    if not directory.is_dir():
        return []
    out = []
    for path in directory.glob("*.json"):
        try:
            out.append(json.loads(path.read_text()))
        except (OSError, json.JSONDecodeError):
            continue
    return out
