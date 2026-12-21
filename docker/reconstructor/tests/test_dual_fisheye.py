import json
from pathlib import Path

import numpy as np
from panorama.projection import layout, pano_from_cam
from reconstructor.dual_fisheye import DualFisheye, view_centre_in_rig, view_rays

OFFSET_M = np.array([0.0, 0.0, -0.0314])  # lens 1 behind lens 0, as on an Insta360 X4


def _dual(metres_per_map_unit: float = 1.0) -> DualFisheye:
    return DualFisheye(np.array([0.0, 0.0, -1.0]), OFFSET_M, 3.0, metres_per_map_unit)


def test_each_dodecahedron_view_goes_to_the_lens_facing_it() -> None:
    dual = _dual()
    lens = {view.name: dual.view_lens(view, 80.0) for view in layout("dodecahedron")}
    assert {name for name, k in lens.items() if k == 1} == {"n120", "d120", "n180", "u180", "n240", "d240"}


def test_a_mask_keeps_only_its_lens_and_leaves_the_band_out() -> None:
    dual = _dual()
    view = next(v for v in layout("dodecahedron") if v.name == "n060")
    rays, inside = view_rays(view, 128, 80.0)
    mask = dual.view_mask(view, 80.0, 128, 0)
    assert 0.85 < mask.sum() / inside.sum() < 0.97
    angle_from_stitch_line = np.degrees(np.arcsin(np.abs(rays[mask] @ np.array([0.0, 0.0, 1.0]))))
    # pure lens 0 where lens 1's off-axis angle exceeds lens 0's by 3 degrees: 1.5 either side of the line
    assert angle_from_stitch_line.min() >= 1.5 - 1e-9


def test_a_lens_1_view_sees_from_lens_1s_centre_in_map_units() -> None:
    views = layout("dodecahedron")
    reference, back = views[0], next(v for v in views if v.name == "n180")
    dual = _dual(metres_per_map_unit=2.5)
    centre_rig = view_centre_in_rig(1, dual, reference)
    np.testing.assert_allclose(pano_from_cam(reference) @ centre_rig, OFFSET_M / 2.5, atol=1e-12)
    assert not view_centre_in_rig(0, dual, reference).any()
    assert not view_centre_in_rig(1, None, back).any()


def test_load(tmp_path: Path) -> None:
    path = tmp_path / "dual_fisheye.json"
    assert DualFisheye.load(path) is None
    path.write_text(
        json.dumps({
            "lens1_axis": [0, 0, -2],
            "lens1_offset_m": OFFSET_M.tolist(),
            "blend_deg": 3,
            "metres_per_map_unit": 2,
        })
    )
    dual = DualFisheye.load(path)
    assert dual is not None
    np.testing.assert_allclose(dual.lens1_axis, [0, 0, -1])
    np.testing.assert_allclose(dual.lens1_offset_map, OFFSET_M / 2)


def test_without_map_units_the_lenses_are_not_modelled(tmp_path: Path) -> None:
    # What the importer writes when it is not told the map's units: the offset cannot be placed.
    path = tmp_path / "dual_fisheye.json"
    path.write_text(json.dumps({"lens1_axis": [0, 0, -1], "lens1_offset_m": OFFSET_M.tolist(), "blend_deg": 3}))
    assert DualFisheye.load(path) is None
