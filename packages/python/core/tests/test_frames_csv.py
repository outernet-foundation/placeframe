from __future__ import annotations

from io import BytesIO, StringIO

import pytest
from numpy import array, float64

from placeframe_core.frames_csv import FRAMES_CSV_HEADER, FramesCsvRow, format_frames_csv_row, parse_frames_csv


def _frames_row(
    timestamp_ms: int, translation: tuple[float, float, float], quaternion: tuple[float, float, float, float]
) -> FramesCsvRow:
    return FramesCsvRow(
        timestamp_ms=timestamp_ms,
        translation=array(translation, dtype=float64),
        rotation_quat_xyzw=array(quaternion, dtype=float64),
    )


FRAMES = [
    _frames_row(1700000000001, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)),
    _frames_row(1700000000002, (0.1, -2.5e-3, 123.456), (0.1, -0.2, 0.3, 0.9)),
    _frames_row(1700000000003, (-2.0, 3.0, -4.0), (-0.7071, 0.0, 0.0, 0.7071)),
]


def _frames_document(frames: list[FramesCsvRow], separator: str) -> str:
    lines = [
        FRAMES_CSV_HEADER,
        *(format_frames_csv_row(frame.timestamp_ms, frame.translation, frame.rotation_quat_xyzw) for frame in frames),
    ]
    return separator.join(lines) + separator


def test_header_is_the_wire_contract() -> None:
    assert FRAMES_CSV_HEADER == "timestamp_ms,tx,ty,tz,qx,qy,qz,qw"


def test_format_row_writes_columns_in_header_order() -> None:
    frame = _frames_row(1700000000001, (1.0, 2.0, 3.0), (4.0, 5.0, 6.0, 7.0))

    line = format_frames_csv_row(frame.timestamp_ms, frame.translation, frame.rotation_quat_xyzw)

    assert line == "1700000000001,1.0,2.0,3.0,4.0,5.0,6.0,7.0"


def test_round_trip_through_lf_lines() -> None:
    parsed = parse_frames_csv(_frames_document(FRAMES, "\n"))

    assert len(parsed) == len(FRAMES)
    for original, round_tripped in zip(FRAMES, parsed, strict=True):
        assert round_tripped.timestamp_ms == original.timestamp_ms
        assert round_tripped.translation.tolist() == original.translation.tolist()
        assert round_tripped.rotation_quat_xyzw.tolist() == original.rotation_quat_xyzw.tolist()
    assert parsed[0].translation.dtype == float64
    assert parsed[0].rotation_quat_xyzw.dtype == float64


def test_round_trip_through_crlf_lines() -> None:
    # The ZED box writer emits CRLF (csv.writer excel dialect); the phone writer emits LF.
    parsed = parse_frames_csv(_frames_document(FRAMES, "\r\n"))

    assert [frame.timestamp_ms for frame in parsed] == [frame.timestamp_ms for frame in FRAMES]


def test_parse_accepts_bytes_and_byte_and_text_streams() -> None:
    document = _frames_document(FRAMES, "\n")
    expected = [frame.timestamp_ms for frame in FRAMES]

    assert [frame.timestamp_ms for frame in parse_frames_csv(document.encode("utf-8"))] == expected
    assert [frame.timestamp_ms for frame in parse_frames_csv(BytesIO(document.encode("utf-8")))] == expected
    assert [frame.timestamp_ms for frame in parse_frames_csv(StringIO(document))] == expected


def test_parse_accepts_a_header_only_document() -> None:
    assert parse_frames_csv(FRAMES_CSV_HEADER + "\n") == []


def test_parse_skips_blank_lines() -> None:
    frame = _frames_row(1700000000001, (0.0, 1.0, 2.0), (0.0, 0.0, 0.0, 1.0))
    document = (
        "\n".join([
            FRAMES_CSV_HEADER,
            "",
            format_frames_csv_row(frame.timestamp_ms, frame.translation, frame.rotation_quat_xyzw),
            "",
        ])
        + "\n"
    )

    assert [parsed_frame.timestamp_ms for parsed_frame in parse_frames_csv(document)] == [1700000000001]


def test_parse_rejects_an_empty_document() -> None:
    with pytest.raises(ValueError, match=r"frames\.csv is empty"):
        parse_frames_csv("")


def test_parse_rejects_a_wrong_header() -> None:
    document = "timestamp,tx,ty,tz,qx,qy,qz,qw\n1700000000001,0.0,0.0,0.0,0.0,0.0,0.0,1.0\n"

    with pytest.raises(ValueError, match="header mismatch"):
        parse_frames_csv(document)


def test_parse_rejects_a_header_with_extra_columns() -> None:
    with pytest.raises(ValueError, match="header mismatch"):
        parse_frames_csv(FRAMES_CSV_HEADER + ",extra\n")


def test_parse_rejects_a_row_with_the_wrong_field_count() -> None:
    document = FRAMES_CSV_HEADER + "\n1700000000001,0.0,0.0,0.0,0.0,0.0,1.0\n"

    with pytest.raises(ValueError, match="line 2 has 7 fields"):
        parse_frames_csv(document)


def test_parse_rejects_a_non_numeric_field() -> None:
    document = FRAMES_CSV_HEADER + "\n1700000000001,0.0,0.0,0.0,0.0,0.0,0.0,not-a-number\n"

    with pytest.raises(ValueError, match="line 2 has a non-numeric field"):
        parse_frames_csv(document)


def test_parse_rejects_a_non_integer_timestamp() -> None:
    document = FRAMES_CSV_HEADER + "\n1700000000001.5,0.0,0.0,0.0,0.0,0.0,0.0,1.0\n"

    with pytest.raises(ValueError, match="line 2 has a non-numeric field"):
        parse_frames_csv(document)


def test_format_rejects_a_wrong_shape_row() -> None:
    frame = FramesCsvRow(
        timestamp_ms=1700000000001,
        translation=array([0.0, 0.0], dtype=float64),
        rotation_quat_xyzw=array([0.0, 0.0, 0.0, 1.0], dtype=float64),
    )

    with pytest.raises(ValueError, match="serialization requires a \\(3,\\) translation and a \\(4,\\) quaternion"):
        format_frames_csv_row(frame.timestamp_ms, frame.translation, frame.rotation_quat_xyzw)
