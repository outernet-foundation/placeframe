"""BLK360 stations: each scan's points, colours and registration into the common BLK frame.

Input is PTX, one file per station or several scans concatenated in one file, as Leica Cyclone
REGISTER 360 exports a registered project ("Export > PTX", one setup per scan). PTX is a
structured scan: a grid of `columns x rows` returns, stored column by column, each line
`x y z intensity [r g b]`, with `0 0 0` marking a direction that returned nothing. Its header
gives the scanner's position and axes and a 4x4 registration matrix, written transposed (the
translation is the fourth row).

Exporters differ in which of the two they fill in. When the matrix is not the identity the points
are in the scanner's own frame and the matrix places them; when it is the identity the points are
already registered and the header's position and axes say where the scanner stood. Both end up
the same here: points in the BLK frame, and `world_from_station` with the scanner at its origin.

A station is kept as its own scan, never merged with the others. Crops are rendered from the
scanner's position, and from there each direction has exactly one return -- the first surface the
laser hit -- so a crop rendered from its own station has no hidden surfaces showing through it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

import numpy as np

from .geometry import Floats, Sim3, apply

STATION_SUFFIX = ".station.npz"
INDEX_FILE = "stations.json"


@dataclass(frozen=True)
class Station:
    name: str
    world_from_station: Sim3  # scale 1: the scanner's pose in the BLK frame
    points: Floats  # (N, 3) returns in the BLK frame
    colors: np.ndarray  # (N, 3) uint8
    grid_shape: tuple[int, int]  # (columns, rows) of the scan's grid, for its angular resolution

    @property
    def centre(self) -> Floats:
        return self.world_from_station[2]

    @property
    def up(self) -> Floats:
        """The scanner's vertical axis in the BLK frame (a BLK360 levels itself; z is up)."""
        return self.world_from_station[1][:, 2]

    def angular_step_deg(self) -> float:
        """Spacing of the scan's returns, from the grid's 360 degree sweep."""
        columns, _ = self.grid_shape
        return 360.0 / max(columns, 1)

    def save(self, directory: Path) -> Path:
        _, rotation, t = self.world_from_station
        path = directory / f"{self.name}{STATION_SUFFIX}"
        np.savez_compressed(
            path,
            rotation=rotation,
            translation=t,
            points=self.points.astype(np.float32),
            colors=self.colors,
            grid_shape=np.asarray(self.grid_shape),
        )
        return path


def load_station(path: Path) -> Station:
    with np.load(path) as data:
        grid = data["grid_shape"]
        return Station(
            name=path.name.removesuffix(STATION_SUFFIX),
            world_from_station=(1.0, data["rotation"].astype(np.float64), data["translation"].astype(np.float64)),
            points=data["points"].astype(np.float64),
            colors=data["colors"],
            grid_shape=(int(grid[0]), int(grid[1])),
        )


def load_stations(directory: Path) -> list[Station]:
    paths = sorted(directory.glob(f"*{STATION_SUFFIX}"))
    if not paths:
        raise FileNotFoundError(f"no {STATION_SUFFIX} files in {directory}; run import-ptx first")
    return [load_station(path) for path in paths]


def write_index(directory: Path, stations: list[Station]) -> None:
    index = [
        {
            "name": station.name,
            "centre": station.centre.tolist(),
            "up": station.up.tolist(),
            "points": len(station.points),
            "grid_shape": list(station.grid_shape),
            "angular_step_deg": station.angular_step_deg(),
        }
        for station in stations
    ]
    (directory / INDEX_FILE).write_text(json.dumps(index, indent=2))


def _floats(line: str, count: int) -> list[float]:
    values = [float(v) for v in line.split()]
    if len(values) < count:
        raise ValueError(f"expected {count} numbers, got {line!r}")
    return values[:count]


def _orthonormal(rotation: Floats) -> Floats:
    u, _, vt = np.linalg.svd(rotation)
    return u @ np.diag([1.0, 1.0, float(np.sign(np.linalg.det(u @ vt)))]) @ vt


def _read_scan(handle: TextIO, first_line: str, name: str) -> Station:
    columns = int(first_line.split()[0])
    rows = int(handle.readline().split()[0])
    position = np.asarray(_floats(handle.readline(), 3))
    axes = np.asarray([_floats(handle.readline(), 3) for _ in range(3)])
    matrix = np.asarray([_floats(handle.readline(), 4) for _ in range(4)]).T  # PTX stores it transposed

    count = columns * rows
    lines = [handle.readline() for _ in range(count)]
    if not lines or not lines[-1]:
        raise ValueError(f"{name}: scan ended before its {count} points")
    try:
        # the fast path: every line the same width, as Cyclone writes them
        data = np.loadtxt(lines, dtype=np.float64, ndmin=2)
    except ValueError:
        # some exporters shorten a non-return to `0 0 0 0.5`: cut every line to the narrowest
        values = [[float(v) for v in line.split()] for line in lines]
        width = min(len(v) for v in values)
        data = np.asarray([v[:width] for v in values], dtype=np.float64)
    width = data.shape[1]
    xyz = data[:, :3]
    returned = np.any(xyz != 0.0, axis=1)
    colors = (
        data[:, 4:7].clip(0, 255).astype(np.uint8)
        if width >= 7
        # no colour exported: intensity (0..1) as grey, which still matches, just less well
        else np.repeat((data[:, 3:4].clip(0, 1) * 255).astype(np.uint8), 3, axis=1)
    )

    registered = not np.allclose(matrix, np.eye(4))
    if registered:
        world_from_station: Sim3 = (1.0, _orthonormal(matrix[:3, :3]), matrix[:3, 3].copy())
        points = apply(world_from_station, xyz[returned])
    else:
        # PTX scanner axes are the station's x, y and z axes, one per row, in the registered frame
        world_from_station = (1.0, _orthonormal(axes.T), position)
        points = xyz[returned]
    return Station(name, world_from_station, points, colors[returned], (columns, rows))


def read_ptx(path: Path) -> Iterator[Station]:
    """Every scan in a PTX file; a file holding several is split into stations `<stem>_<k>`."""
    with path.open() as handle:
        scans: list[Station] = []
        index = 0
        while True:
            line = handle.readline()
            if not line:
                break
            if not line.strip():
                continue
            scans.append(_read_scan(handle, line, f"{path.stem}_{index}"))
            index += 1
    if len(scans) == 1:
        only = scans[0]
        scans = [Station(path.stem, only.world_from_station, only.points, only.colors, only.grid_shape)]
    yield from scans


def write_ptx(path: Path, station: Station, grid_points: Floats, grid_colors: np.ndarray) -> None:
    """A scan as PTX, registered by its matrix: points in the scanner frame. For tests and fixtures.

    `grid_points` holds all `columns x rows` directions in the scanner frame, column-major, with
    `0 0 0` for directions that returned nothing.
    """
    _, rotation, t = station.world_from_station
    matrix = np.eye(4)
    matrix[:3, :3] = rotation
    matrix[:3, 3] = t
    columns, rows = station.grid_shape
    with path.open("w") as handle:
        handle.write(f"{columns}\n{rows}\n")
        handle.write(" ".join(f"{v:.6f}" for v in t) + "\n")
        for axis in rotation.T:
            handle.write(" ".join(f"{v:.6f}" for v in axis) + "\n")
        for row in matrix.T:
            handle.write(" ".join(f"{v:.9f}" for v in row) + "\n")
        for point, color in zip(grid_points, grid_colors, strict=True):
            handle.write(
                f"{point[0]:.5f} {point[1]:.5f} {point[2]:.5f} 0.5 {int(color[0])} {int(color[1])} {int(color[2])}\n"
            )
