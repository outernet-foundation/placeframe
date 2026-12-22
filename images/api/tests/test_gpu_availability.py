from __future__ import annotations

import threading
from asyncio import run
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from src import gpu_availability
from src.gpu_availability import AVAILABILITY_TTL_S, reconstruction_schedulable
from src.settings import get_settings
from test_settings import REQUIRED_ENV


class OrchestratorStubHandler(BaseHTTPRequestHandler):
    state_body = '{"reconstruction_available": true}'
    status = 200

    def do_GET(self) -> None:
        if self.path != "/state":
            self.send_error(404)
            return
        server = self.server
        assert isinstance(server, CountingHTTPServer)
        server.requests += 1
        body = self.state_body.encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, message_format: str, *args: object) -> None:
        pass


class CountingHTTPServer(HTTPServer):
    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, OrchestratorStubHandler)
        self.requests = 0


class MutableClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@contextmanager
def orchestrator_stub(state_body: str, status: int = 200) -> Iterator[CountingHTTPServer]:
    OrchestratorStubHandler.state_body = state_body
    OrchestratorStubHandler.status = status
    server = CountingHTTPServer(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join()


@pytest.fixture(autouse=True)
def fresh_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name, value in REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("LOCALIZER_ROUTER_MANAGED", raising=False)
    gpu_availability.availability_cache = None
    get_settings.cache_clear()
    yield
    gpu_availability.availability_cache = None
    get_settings.cache_clear()


def configure(monkeypatch: pytest.MonkeyPatch, managed: str, address: str) -> None:
    monkeypatch.setenv("LOCALIZER_ROUTER_MANAGED", managed)
    monkeypatch.setenv("LOCALIZER_ROUTER_ADDRESS", address)
    get_settings.cache_clear()


def test_unmanaged_never_polls_the_router(monkeypatch: pytest.MonkeyPatch) -> None:
    with orchestrator_stub('{"reconstruction_available": false}') as stub:
        configure(monkeypatch, "false", f"http://127.0.0.1:{stub.server_address[1]}")

        assert run(reconstruction_schedulable()) is True

    assert stub.requests == 0


def test_a_pinned_out_orchestrator_reports_unschedulable(monkeypatch: pytest.MonkeyPatch) -> None:
    with orchestrator_stub('{"reconstruction_available": false}') as stub:
        configure(monkeypatch, "true", f"http://127.0.0.1:{stub.server_address[1]}")

        assert run(reconstruction_schedulable()) is False

    assert stub.requests == 1


def test_the_cached_availability_serves_subsequent_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    with orchestrator_stub('{"reconstruction_available": false}') as stub:
        configure(monkeypatch, "true", f"http://127.0.0.1:{stub.server_address[1]}")

        assert run(reconstruction_schedulable()) is False
        assert run(reconstruction_schedulable()) is False

    assert stub.requests == 1


def test_the_cache_expires_after_the_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    with orchestrator_stub('{"reconstruction_available": true}') as stub:
        configure(monkeypatch, "true", f"http://127.0.0.1:{stub.server_address[1]}")

        clock = MutableClock()
        monkeypatch.setattr(gpu_availability, "monotonic", clock)
        assert run(reconstruction_schedulable()) is True

        clock.now += AVAILABILITY_TTL_S
        assert run(reconstruction_schedulable()) is True

    assert stub.requests == 2


def test_an_unreachable_orchestrator_reads_as_schedulable(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch, "true", "http://127.0.0.1:1")

    assert run(reconstruction_schedulable()) is True


def test_a_body_without_the_availability_bits_reads_as_schedulable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with orchestrator_stub("{}") as stub:
        configure(monkeypatch, "true", f"http://127.0.0.1:{stub.server_address[1]}")

        assert run(reconstruction_schedulable()) is True

    assert stub.requests == 1
