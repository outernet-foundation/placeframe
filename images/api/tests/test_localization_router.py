from __future__ import annotations

import threading
from asyncio import run
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from json import dumps, loads
from typing import Any, ClassVar
from uuid import UUID, uuid4

import pytest
from datamodels.public_dtos import LocalizationMapRead
from litestar import Litestar
from litestar.di import Provide
from litestar.exceptions import HTTPException
from litestar.testing import TestClient
from placeframe_core.camera_config import CameraConfig
from placeframe_core.localization_metrics import CalibrationEstimate, LocalizationMetrics
from placeframe_core.transform import Float3, Float4, Transform
from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

from src.routers import localization as localization_module
from src.routers.localization import (
    STATE_BUNDLE_MAX_BASE64_CHARS,
    UNAVAILABLE_DETAIL,
    localize_image,
    resolve_localizer_address,
)
from src.settings import get_settings
from test_settings import REQUIRED_ENV

NOW = datetime(2026, 1, 1, tzinfo=UTC)
CAMERA_CONFIG = CameraConfig(width=640, height=480, orientation="TOP_LEFT", fx=500.0, fy=500.0, cx=320.0, cy=240.0)
JsonValue = str | int | float | bool | list["JsonValue"] | dict[str, "JsonValue"] | None


class RouterStubHandler(BaseHTTPRequestHandler):
    response_body = '{"address": null, "retry_after_seconds": 60}'

    def do_GET(self) -> None:
        if self.path != "/localizer-address":
            self.send_error(404)
            return
        body = self.response_body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, message_format: str, *args: object) -> None:
        pass


class LocalizerStubHandler(BaseHTTPRequestHandler):
    response_body = "[]"
    captured_fields: ClassVar[list[dict[str, str]]] = []

    def do_POST(self) -> None:
        if self.path != "/localization":
            self.send_error(404)
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        boundary = self.headers.get("Content-Type", "").split("boundary=")[-1].split(";")[0].strip().encode()
        fields: dict[str, str] = {}
        for part in body.split(b"--" + boundary):
            headers, separator, value = part.partition(b"\r\n\r\n")
            if not separator or b"filename=" in headers or b'name="' not in headers:
                continue
            name = headers.split(b'name="')[1].split(b'"')[0].decode()
            fields[name] = value.removesuffix(b"\r\n").decode()
        LocalizerStubHandler.captured_fields.append(fields)
        encoded = self.response_body.encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, message_format: str, *args: object) -> None:
        pass


class StubResult:
    def __init__(self, manifest_rows: list[tuple[UUID, dict[str, Any]]]) -> None:
        self.manifest_rows = manifest_rows

    def all(self) -> list[tuple[UUID, dict[str, Any]]]:
        return self.manifest_rows


class StubManifests:
    rows: ClassVar[list[tuple[UUID, dict[str, Any]]]] = []


@contextmanager
def router_stub(body: str) -> Iterator[str]:
    RouterStubHandler.response_body = body
    server = HTTPServer(("127.0.0.1", 0), RouterStubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        thread.join()


@pytest.fixture(autouse=True)
def fresh_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("LOCALIZER_ROUTER_MANAGED", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def configure(monkeypatch: pytest.MonkeyPatch, managed: str, address: str) -> None:
    monkeypatch.setenv("LOCALIZER_ROUTER_MANAGED", managed)
    monkeypatch.setenv("LOCALIZER_ROUTER_ADDRESS", address)
    get_settings.cache_clear()


def test_managed_query_returns_the_reported_address(monkeypatch: pytest.MonkeyPatch) -> None:
    with router_stub('{"address": "http://localizer:8000", "retry_after_seconds": 0}') as stub_url:
        configure(monkeypatch, "true", stub_url)

        assert run(resolve_localizer_address()) == "http://localizer:8000"


def test_managed_null_address_is_unavailable_with_a_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    with router_stub('{"address": null, "retry_after_seconds": 60}') as stub_url:
        configure(monkeypatch, "true", stub_url)

        with pytest.raises(HTTPException) as excinfo:
            run(resolve_localizer_address())

    assert excinfo.value.status_code == 503
    assert excinfo.value.detail == UNAVAILABLE_DETAIL
    assert excinfo.value.headers == {"Retry-After": "60"}


def test_managed_pinned_out_null_is_unavailable_without_a_retry_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with router_stub('{"address": null, "retry_after_seconds": null}') as stub_url:
        configure(monkeypatch, "true", stub_url)

        with pytest.raises(HTTPException) as excinfo:
            run(resolve_localizer_address())

    assert excinfo.value.status_code == 503
    assert excinfo.value.detail == UNAVAILABLE_DETAIL
    assert excinfo.value.headers is None


def test_managed_unreachable_router_is_unavailable_without_a_retry_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch, "true", "http://127.0.0.1:1")

    with pytest.raises(HTTPException) as excinfo:
        run(resolve_localizer_address())

    assert excinfo.value.status_code == 503
    assert excinfo.value.detail == UNAVAILABLE_DETAIL
    assert excinfo.value.headers is None


def test_unmanaged_forwards_directly_without_querying_the_router(monkeypatch: pytest.MonkeyPatch) -> None:
    with router_stub('{"address": null, "retry_after_seconds": 60}') as stub_url:
        configure(monkeypatch, "false", stub_url)

        assert run(resolve_localizer_address()) == f"{stub_url}/"


def test_null_entries_compose_one_entry_per_requested_map(monkeypatch: pytest.MonkeyPatch) -> None:
    map_null = uuid4()
    map_success = uuid4()
    reconstruction_null = uuid4()
    reconstruction_success = uuid4()
    map_rows = [_map_row(map_null, reconstruction_null), _map_row(map_success, reconstruction_success)]
    response_body = dumps([
        {
            "id": str(reconstruction_null),
            "transform": None,
            "metrics": _metrics().model_dump(),
            "state_bundle": "null-entry-bundle",
            "calibration_estimate": None,
        },
        {
            "id": str(reconstruction_success),
            "transform": _transform().model_dump(),
            "metrics": _metrics().model_dump(),
            "state_bundle": "success-bundle",
            "calibration_estimate": _estimate().model_dump(),
        },
    ])

    monkeypatch.setattr(AsyncSession, "execute", _stub_execute)
    monkeypatch.setattr(localization_module, "fetch_localization_maps", partial(_maps_by_id, map_rows))
    StubManifests.rows = [(row.reconstruction_id, {"metrics": {}}) for row in map_rows]

    with localizer_stub(response_body) as (stub_url, _captured):
        configure(monkeypatch, "false", stub_url)

        with TestClient(app=localization_test_app) as client:
            response = _post_localize(client, [map_null, map_success])

    assert response.status_code == 201
    null_entry, success_entry = response.json()

    assert null_entry["id"] == str(map_null)
    assert null_entry["camera_from_map_transform"] is None
    assert null_entry["map_transform"] is None
    assert null_entry["metrics"]["num_inliers"] == 100
    assert null_entry["state_bundle"] == "null-entry-bundle"
    assert null_entry["calibration_estimate"] is None

    assert success_entry["id"] == str(map_success)
    assert success_entry["camera_from_map_transform"]["translation"] == {"x": 1.0, "y": 2.0, "z": 3.0}
    assert success_entry["map_transform"]["translation"] == {"x": 10.0, "y": 20.0, "z": 30.0}
    assert success_entry["map_transform"]["rotation"] == {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0}
    assert success_entry["metrics"]["num_inliers"] == 100
    assert success_entry["state_bundle"] == "success-bundle"
    assert success_entry["calibration_estimate"]["sample_count"] == 600


def test_a_state_bundle_over_the_cap_is_a_malformed_request(monkeypatch: pytest.MonkeyPatch) -> None:
    map_id = uuid4()
    reconstruction_id = uuid4()
    map_rows = [_map_row(map_id, reconstruction_id)]
    response_body = dumps([_success_entry(reconstruction_id, "reply-bundle")])

    monkeypatch.setattr(AsyncSession, "execute", _stub_execute)
    monkeypatch.setattr(localization_module, "fetch_localization_maps", partial(_maps_by_id, map_rows))
    StubManifests.rows = [(reconstruction_id, {"metrics": {}})]

    over_cap_bundle = "A" * (STATE_BUNDLE_MAX_BASE64_CHARS + 1)
    at_cap_bundle = "B" * STATE_BUNDLE_MAX_BASE64_CHARS

    with localizer_stub(response_body) as (stub_url, captured):
        configure(monkeypatch, "false", stub_url)

        with TestClient(app=localization_test_app) as client:
            over_cap = _post_localize(client, [map_id], state_bundle=over_cap_bundle)
            at_cap = _post_localize(client, [map_id], state_bundle=at_cap_bundle)

    assert over_cap.status_code == 422
    assert len(captured) == 1
    assert captured[0]["state_bundle"] == at_cap_bundle
    assert at_cap.status_code == 201
    assert at_cap.json()[0]["state_bundle"] == "reply-bundle"


def test_the_tracked_request_fields_forward_opaquely_and_the_reply_estimate_passes_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    map_id = uuid4()
    reconstruction_id = uuid4()
    map_rows = [_map_row(map_id, reconstruction_id)]
    estimate = _estimate()
    vio_pose = _transform()
    response_body = dumps([_success_entry(reconstruction_id, "reply-bundle", estimate)])

    monkeypatch.setattr(AsyncSession, "execute", _stub_execute)
    monkeypatch.setattr(localization_module, "fetch_localization_maps", partial(_maps_by_id, map_rows))
    StubManifests.rows = [(reconstruction_id, {"metrics": {}})]

    with localizer_stub(response_body) as (stub_url, captured):
        configure(monkeypatch, "false", stub_url)

        with TestClient(app=localization_test_app) as client:
            response = _post_localize(
                client,
                [map_id],
                state_bundle="opaque-bundle",
                calibration_estimate=dumps(estimate.model_dump()),
                vio_pose=vio_pose,
                diagnostics="full",
            )

    assert response.status_code == 201
    forwarded = captured[0]
    assert forwarded["state_bundle"] == "opaque-bundle"
    assert loads(forwarded["calibration_estimate"]) == estimate.model_dump()
    assert loads(forwarded["vio_pose"]) == vio_pose.model_dump()
    assert forwarded["diagnostics"] == "full"
    entry = response.json()[0]
    assert entry["state_bundle"] == "reply-bundle"
    assert entry["calibration_estimate"] == estimate.model_dump()


def test_a_garbage_estimate_echo_forwards_no_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    map_id = uuid4()
    reconstruction_id = uuid4()
    map_rows = [_map_row(map_id, reconstruction_id)]
    response_body = dumps([_success_entry(reconstruction_id, "reply-bundle")])

    monkeypatch.setattr(AsyncSession, "execute", _stub_execute)
    monkeypatch.setattr(localization_module, "fetch_localization_maps", partial(_maps_by_id, map_rows))
    StubManifests.rows = [(reconstruction_id, {"metrics": {}})]

    with localizer_stub(response_body) as (stub_url, captured):
        configure(monkeypatch, "false", stub_url)

        with TestClient(app=localization_test_app) as client:
            response = _post_localize(client, [map_id], calibration_estimate="not-json")

    assert response.status_code == 201
    assert "calibration_estimate" not in captured[0]
    assert response.json()[0]["calibration_estimate"] is None


async def _stub_execute(session: AsyncSession, statement: Select[tuple[UUID, dict[str, Any]]]) -> StubResult:
    return StubResult(StubManifests.rows)


async def _provide_stub_session() -> AsyncGenerator[AsyncSession]:
    yield AsyncSession()


async def _maps_by_id(
    map_rows: list[LocalizationMapRead], session: AsyncSession, map_ids: list[UUID]
) -> list[LocalizationMapRead]:
    return [row for row in map_rows if row.id in map_ids]


@contextmanager
def localizer_stub(body: str) -> Iterator[tuple[str, list[dict[str, str]]]]:
    LocalizerStubHandler.response_body = body
    LocalizerStubHandler.captured_fields = []
    server = HTTPServer(("127.0.0.1", 0), LocalizerStubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", LocalizerStubHandler.captured_fields
    finally:
        server.shutdown()
        thread.join()


def _map_row(map_id: UUID, reconstruction_id: UUID) -> LocalizationMapRead:
    return LocalizationMapRead(
        id=map_id,
        reconstruction_id=reconstruction_id,
        position_x=10.0,
        position_y=20.0,
        position_z=30.0,
        rotation_x=0.0,
        rotation_y=0.0,
        rotation_z=0.0,
        rotation_w=1.0,
        active=True,
        color=0,
        created_at=NOW,
        updated_at=NOW,
    )


def _estimate() -> CalibrationEstimate:
    return CalibrationEstimate(
        camera_config=CAMERA_CONFIG,
        head_from_camera_pose=_transform(),
        held_out_residual=1.0,
        sample_count=600,
    )


def _success_entry(
    reconstruction_id: UUID, state_bundle: str, estimate: CalibrationEstimate | None = None
) -> dict[str, JsonValue]:
    entry: dict[str, JsonValue] = {
        "id": str(reconstruction_id),
        "transform": _transform().model_dump(),
        "metrics": _metrics().model_dump(),
        "state_bundle": state_bundle,
    }
    if estimate is not None:
        entry["calibration_estimate"] = estimate.model_dump()
    return entry


def _transform() -> Transform:
    return Transform(translation=Float3(x=1.0, y=2.0, z=3.0), rotation=Float4(x=0.0, y=0.0, z=0.0, w=1.0))


def _metrics() -> LocalizationMetrics:
    return LocalizationMetrics(
        inlier_ratio=0.5,
        reprojection_error_median=1.0,
        num_inliers=100,
        num_correspondences=200,
        num_matches=300,
        inlier_coverage=0.4,
        confidence_tight=0.9,
        confidence_loose=0.9,
        confidence_is_calibrated=True,
        pipeline_version="test",
    )


def _post_localize(
    client: TestClient,
    map_ids: list[UUID],
    state_bundle: str | None = None,
    calibration_estimate: str | None = None,
    vio_pose: Transform | None = None,
    diagnostics: str | None = None,
):
    data = {
        "map_ids": dumps([str(map_id) for map_id in map_ids]),
        "camera_config": dumps(CAMERA_CONFIG.model_dump()),
        "axis_convention": "UNITY",
    }
    if state_bundle is not None:
        data["state_bundle"] = state_bundle
    if calibration_estimate is not None:
        data["calibration_estimate"] = calibration_estimate
    if vio_pose is not None:
        data["vio_pose"] = dumps(vio_pose.model_dump())
    if diagnostics is not None:
        data["diagnostics"] = diagnostics

    return client.post("/", data=data, files={"image": ("frame.jpg", b"image-bytes", "image/jpeg")})


localization_test_app = Litestar(
    route_handlers=[localize_image],
    dependencies={"session": Provide(_provide_stub_session)},
)
