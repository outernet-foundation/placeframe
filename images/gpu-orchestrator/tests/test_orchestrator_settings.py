from __future__ import annotations

import logging

import pytest
from gpu_orchestrator.settings import (
    GPU_SLOTS_FLOOR,
    IDLE_WINDOW_FLOOR_S,
    PIN_FLOOR,
    POLL_INTERVAL_FLOOR_S,
    Settings,
)

BASE_VALUES = {
    "compose_project": "placeframe-core-cuda",
    "lease_server_url": "http://lease-server:8000",
    "localizer_url": "http://localizer:8000",
}
ENV_NAMES = (
    "GPU_SLOTS",
    "PINNED_LOCALIZERS",
    "PINNED_RECONSTRUCTORS",
    "GPU_IDLE_WINDOW_S",
    "GPU_POLL_INTERVAL_S",
    "GPU_RETRY_AFTER_SECONDS",
)


@pytest.fixture(autouse=True)
def clean_gpu_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*ENV_NAMES, "LEASE_SERVER_URL", "LOCALIZER_URL"):
        monkeypatch.delenv(name, raising=False)


def build(**overrides: object) -> Settings:
    values: dict[str, object] = {**BASE_VALUES, **overrides}
    return Settings.model_validate(values)


def test_defaults_match_the_values_grammar() -> None:
    settings = build()

    assert settings.gpu_slots == 1
    assert settings.pinned_localizers == 0
    assert settings.pinned_reconstructors == 0
    assert settings.idle_window_seconds == 600
    assert settings.poll_interval_seconds == 15
    assert settings.retry_after_s == 60


def test_env_names_map_to_the_values_grammar(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (
        ("GPU_SLOTS", "3"),
        ("PINNED_LOCALIZERS", "2"),
        ("PINNED_RECONSTRUCTORS", "0"),
        ("GPU_IDLE_WINDOW_S", "120"),
        ("GPU_POLL_INTERVAL_S", "30"),
        ("GPU_RETRY_AFTER_SECONDS", "90"),
        ("COMPOSE_PROJECT_NAME", "placeframe-core-rocm"),
        ("LEASE_SERVER_URL", "http://lease-server:9000"),
        ("LOCALIZER_URL", "http://localizer:9000"),
    ):
        monkeypatch.setenv(name, value)

    settings = Settings.model_validate({})

    assert settings.gpu_slots == 3
    assert settings.pinned_localizers == 2
    assert settings.pinned_reconstructors == 0
    assert settings.idle_window_seconds == 120
    assert settings.poll_interval_seconds == 30
    assert settings.retry_after_s == 90
    assert settings.compose_project == "placeframe-core-rocm"
    assert settings.lease_server_url == "http://lease-server:9000"
    assert settings.localizer_url == "http://localizer:9000"


def test_idle_window_below_the_floor_clamps_with_an_error_log(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger="gpu_orchestrator.settings"):
        settings = build(idle_window_seconds=10)

    assert settings.idle_window_seconds == IDLE_WINDOW_FLOOR_S
    assert "GPU_IDLE_WINDOW_S=10" in caplog.text


def test_poll_interval_below_the_floor_clamps_with_an_error_log(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger="gpu_orchestrator.settings"):
        settings = build(poll_interval_seconds=1)

    assert settings.poll_interval_seconds == POLL_INTERVAL_FLOOR_S
    assert "GPU_POLL_INTERVAL_S=1" in caplog.text


def test_gpu_slots_below_one_clamps_with_an_error_log(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger="gpu_orchestrator.settings"):
        settings = build(gpu_slots=0)

    assert settings.gpu_slots == GPU_SLOTS_FLOOR
    assert "GPU_SLOTS=0" in caplog.text


def test_negative_pins_clamp_to_zero_with_error_logs(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger="gpu_orchestrator.settings"):
        settings = build(pinned_localizers=-1, pinned_reconstructors=-3)

    assert settings.pinned_localizers == PIN_FLOOR
    assert settings.pinned_reconstructors == PIN_FLOOR
    assert "PINNED_LOCALIZERS=-1" in caplog.text
    assert "PINNED_RECONSTRUCTORS=-3" in caplog.text


def test_a_pin_sum_above_the_slots_clamps_with_an_error_log(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR, logger="gpu_orchestrator.settings"):
        settings = build(gpu_slots=2, pinned_localizers=2, pinned_reconstructors=2)

    assert settings.pinned_localizers == 2
    assert settings.pinned_reconstructors == 0
    assert "PINNED_LOCALIZERS=2 plus PINNED_RECONSTRUCTORS=2 exceeds GPU_SLOTS=2" in caplog.text


def test_values_at_the_floors_are_kept() -> None:
    settings = build(
        gpu_slots=GPU_SLOTS_FLOOR,
        pinned_localizers=PIN_FLOOR,
        pinned_reconstructors=PIN_FLOOR,
        idle_window_seconds=IDLE_WINDOW_FLOOR_S,
        poll_interval_seconds=POLL_INTERVAL_FLOOR_S,
    )

    assert settings.gpu_slots == GPU_SLOTS_FLOOR
    assert settings.pinned_localizers == PIN_FLOOR
    assert settings.pinned_reconstructors == PIN_FLOOR
    assert settings.idle_window_seconds == IDLE_WINDOW_FLOOR_S
    assert settings.poll_interval_seconds == POLL_INTERVAL_FLOOR_S
