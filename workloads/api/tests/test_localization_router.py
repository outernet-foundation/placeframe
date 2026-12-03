from __future__ import annotations

import threading
from asyncio import run
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import TracebackType
from typing import ClassVar, Self
from uuid import UUID

import pytest
from httpx import ConnectError
from litestar.exceptions import HTTPException
from placeframe_localizer_client import Configuration
from placeframe_localizer_client.models.axis_convention import AxisConvention
from placeframe_localizer_client.models.float3 import Float3
from placeframe_localizer_client.models.float4 import Float4
from placeframe_localizer_client.models.localization import Localization
from placeframe_localizer_client.models.localization_metrics import LocalizationMetrics
from placeframe_localizer_client.models.pinhole_camera_config import PinholeCameraConfig
from placeframe_localizer_client.models.reconstruction_metrics import ReconstructionMetrics
from placeframe_localizer_client.models.transform import Transform

from src.routers import localization
from src.routers.localization import (
    LocalizerAddress,
    UNAVAILABLE_DETAIL,
    request_localizations,
    resolve_localizer_address,
)
from src.settings import get_settings
from test_settings import REQUIRED_ENV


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


class FakeApiClient:
    def __init__(self, configuration: Configuration) -> None:
        self.host = configuration.host

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None
    ) -> None:
        return None


class FakeDefaultApi:
    # The first refusals calls raise ConnectError and later calls return result
    attempt_clients: ClassVar[list[FakeApiClient]] = []
    refusals: ClassVar[int] = 0
    result: ClassVar[list[Localization]] = []

    def __init__(self, api_client: FakeApiClient) -> None:
        self.api_client = api_client

    async def localize_image(
        self,
        reconstruction_ids: list[UUID],
        metrics: dict[str, ReconstructionMetrics],
        camera_config: PinholeCameraConfig,
        axis_convention: AxisConvention,
        image: bytes,
        retrieval_top_k: int | None,
        ransac_threshold: float | None,
    ) -> list[Localization]:
        FakeDefaultApi.attempt_clients.append(self.api_client)
        if len(FakeDefaultApi.attempt_clients) <= FakeDefaultApi.refusals:
            raise ConnectError("connection refused")
        return FakeDefaultApi.result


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


@pytest.fixture(autouse=True)
def fresh_fakes() -> None:
    FakeDefaultApi.attempt_clients.clear()
    FakeDefaultApi.refusals = 0
    FakeDefaultApi.result = []


def configure(monkeypatch: pytest.MonkeyPatch, managed: str, address: str) -> None:
    monkeypatch.setenv("LOCALIZER_ROUTER_MANAGED", managed)
    monkeypatch.setenv("LOCALIZER_ROUTER_ADDRESS", address)
    get_settings.cache_clear()


def run_request_localizations() -> list[Localization]:
    return run(
        request_localizations(
            address="http://localizer:8000",
            retry_after_seconds=60,
            reconstruction_ids=[],
            metrics={},
            camera_config=PinholeCameraConfig(
                width=64, height=48, orientation="TOP_LEFT", fx=1.0, fy=1.0, cx=0.0, cy=0.0
            ),
            axis_convention=AxisConvention.OPENCV,
            image=b"query-image-bytes",
            retrieval_top_k=None,
            ransac_threshold=None,
        )
    )


def test_managed_query_returns_the_reported_address(monkeypatch: pytest.MonkeyPatch) -> None:
    with router_stub('{"address": "http://localizer:8000", "retry_after_seconds": 0}') as stub_url:
        configure(monkeypatch, "true", stub_url)

        assert run(resolve_localizer_address()) == LocalizerAddress(
            address="http://localizer:8000", retry_after_seconds=0
        )


def test_managed_null_address_is_unavailable_with_a_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    with router_stub('{"address": null, "retry_after_seconds": 60}') as stub_url:
        configure(monkeypatch, "true", stub_url)

        with pytest.raises(HTTPException) as excinfo:
            run(resolve_localizer_address())

    assert excinfo.value.status_code == 503
    assert excinfo.value.detail == UNAVAILABLE_DETAIL
    assert excinfo.value.headers == {"Retry-After": "60"}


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

        assert run(resolve_localizer_address()) == LocalizerAddress(address=f"{stub_url}/", retry_after_seconds=0)


def test_refused_connection_is_retried_once_on_a_fresh_client(monkeypatch: pytest.MonkeyPatch) -> None:
    scripted_result = [
        Localization(
            id=UUID("00000000-0000-0000-0000-000000000001"),
            transform=Transform(translation=Float3(x=0.0, y=0.0, z=0.0), rotation=Float4(x=0.0, y=0.0, z=0.0, w=1.0)),
            metrics=LocalizationMetrics(
                inlier_ratio=1.0,
                reprojection_error_median=0.0,
                num_inliers=1,
                num_correspondences=1,
                num_matches=1,
                inlier_coverage=1.0,
                confidence_tight=1.0,
                confidence_loose=1.0,
                confidence_is_calibrated=True,
                measurement_covariance=[[0.0]],
                pnp_covariance=[[0.0]],
                pipeline_version="scripted",
            ),
        )
    ]
    FakeDefaultApi.refusals = 1
    FakeDefaultApi.result = scripted_result
    monkeypatch.setattr(localization, "ApiClient", FakeApiClient)
    monkeypatch.setattr(localization, "DefaultApi", FakeDefaultApi)

    result = run_request_localizations()

    assert result == scripted_result
    assert len(FakeDefaultApi.attempt_clients) == 2
    assert FakeDefaultApi.attempt_clients[0] is not FakeDefaultApi.attempt_clients[1]
    hosts = [client.host for client in FakeDefaultApi.attempt_clients]
    assert hosts == ["http://localizer:8000", "http://localizer:8000"]


def test_refused_twice_is_unavailable_with_the_retry_after_header(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeDefaultApi.refusals = 2
    monkeypatch.setattr(localization, "ApiClient", FakeApiClient)
    monkeypatch.setattr(localization, "DefaultApi", FakeDefaultApi)

    with pytest.raises(HTTPException) as excinfo:
        run_request_localizations()

    assert excinfo.value.status_code == 503
    assert excinfo.value.detail == UNAVAILABLE_DETAIL
    assert excinfo.value.headers == {"Retry-After": "60"}
    assert len(FakeDefaultApi.attempt_clients) == 2
