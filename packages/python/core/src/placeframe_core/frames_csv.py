from __future__ import annotations

from csv import reader
from io import StringIO
from typing import IO, NamedTuple, TextIO

from numpy import array, dtype, float64, ndarray


FRAMES_CSV_COLUMNS: tuple[str, ...] = ("timestamp_ms", "tx", "ty", "tz", "qx", "qy", "qz", "qw")
FRAMES_CSV_HEADER = ",".join(FRAMES_CSV_COLUMNS)


class FramesCsvRow(NamedTuple):
    timestamp_ms: int
    translation: ndarray[tuple[int], dtype[float64]]
    rotation_quat_xyzw: ndarray[tuple[int], dtype[float64]]


def parse_frames_csv(source: str | bytes | TextIO | IO[bytes]) -> list[FramesCsvRow]:
    rows = list(reader(StringIO(_text_from_source(source), newline="")))
    if not rows:
        raise ValueError(f"frames.csv is empty, expected header {FRAMES_CSV_HEADER}")
    if rows[0] != list(FRAMES_CSV_COLUMNS):
        raise ValueError(f"frames.csv header mismatch, expected {FRAMES_CSV_HEADER}, found {','.join(rows[0])}")
    frame_rows: list[FramesCsvRow] = []
    for line_number, row in enumerate(rows[1:], start=2):
        if not row:
            continue
        if len(row) != len(FRAMES_CSV_COLUMNS):
            raise ValueError(f"frames.csv line {line_number} has {len(row)} fields, expected {len(FRAMES_CSV_COLUMNS)}")
        try:
            timestamp_ms = int(row[0])
            translation = array([float(row[1]), float(row[2]), float(row[3])], dtype=float64)
            rotation_quat_xyzw = array([float(row[4]), float(row[5]), float(row[6]), float(row[7])], dtype=float64)
        except ValueError as error:
            raise ValueError(f"frames.csv line {line_number} has a non-numeric field: {error}") from error
        frame_rows.append(
            FramesCsvRow(timestamp_ms=timestamp_ms, translation=translation, rotation_quat_xyzw=rotation_quat_xyzw)
        )
    return frame_rows


def format_frames_csv_row(
    timestamp_ms: int,
    translation: ndarray[tuple[int], dtype[float64]],
    rotation_quat_xyzw: ndarray[tuple[int], dtype[float64]],
) -> str:
    if translation.shape != (3,) or rotation_quat_xyzw.shape != (4,):
        raise ValueError(
            f"frames.csv row serialization requires a (3,) translation and a (4,) quaternion,"
            f" got shapes {translation.shape} and {rotation_quat_xyzw.shape}"
        )
    fields = [
        str(timestamp_ms),
        *(str(float(value)) for value in translation),
        *(str(float(value)) for value in rotation_quat_xyzw),
    ]
    return ",".join(fields)


def _text_from_source(source: str | bytes | TextIO | IO[bytes]) -> str:
    if isinstance(source, str):
        return source
    if isinstance(source, bytes):
        return source.decode("utf-8")
    contents = source.read()
    if isinstance(contents, str):
        return contents
    return contents.decode("utf-8")
