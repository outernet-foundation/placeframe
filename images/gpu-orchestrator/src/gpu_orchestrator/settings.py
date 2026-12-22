from __future__ import annotations

from logging import getLogger
from typing import Self

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

IDLE_WINDOW_FLOOR_S = 60
POLL_INTERVAL_FLOOR_S = 5
GPU_SLOTS_FLOOR = 1
PIN_FLOOR = 0

logger = getLogger(__name__)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_parse_none_str="", populate_by_name=True)

    gpu_slots: int = Field(
        default=1,
        validation_alias="GPU_SLOTS",
        description="Total GPU slots the reconcile loop pools localizer and reconstructor containers over; values below 1 clamp to the floor.",
    )
    pinned_localizers: int = Field(
        default=0,
        validation_alias="PINNED_LOCALIZERS",
        description="Localizer instances the loop keeps running regardless of demand; clamps so the pins sum within GPU_SLOTS.",
    )
    pinned_reconstructors: int = Field(
        default=0,
        validation_alias="PINNED_RECONSTRUCTORS",
        description="Reconstructor instances the loop keeps running regardless of demand; clamps so the pins sum within GPU_SLOTS.",
    )
    idle_window_seconds: int = Field(
        default=600,
        validation_alias="GPU_IDLE_WINDOW_S",
        description="Seconds after the last localization heartbeat that localization demand stays active; floor 60.",
    )
    poll_interval_seconds: int = Field(
        default=15,
        validation_alias="GPU_POLL_INTERVAL_S",
        description="Seconds between reconcile passes; floor 5.",
    )
    retry_after_s: int = Field(
        default=60,
        validation_alias="GPU_RETRY_AFTER_SECONDS",
        description="Retry-After seconds the localizer-address route reports while no localizer is warm.",
    )
    compose_project: str = Field(
        validation_alias="COMPOSE_PROJECT_NAME", description="Compose project name the container pool is scoped to."
    )
    lease_server_url: str = Field(
        validation_alias="LEASE_SERVER_URL", description="Base URL of the lease-server the loop polls for queue demand."
    )
    localizer_url: str = Field(
        validation_alias="LOCALIZER_URL",
        description="Template URL whose scheme and port the loop rebuilds around each localizer container's name.",
    )

    @model_validator(mode="after")
    def clamp_boot_floors(self) -> Self:
        if self.gpu_slots < GPU_SLOTS_FLOOR:
            logger.error("GPU_SLOTS=%d below floor %d; clamping to the floor", self.gpu_slots, GPU_SLOTS_FLOOR)
            self.gpu_slots = GPU_SLOTS_FLOOR
        if self.pinned_localizers < PIN_FLOOR:
            logger.error(
                "PINNED_LOCALIZERS=%d below floor %d; clamping to the floor", self.pinned_localizers, PIN_FLOOR
            )
            self.pinned_localizers = PIN_FLOOR
        if self.pinned_reconstructors < PIN_FLOOR:
            logger.error(
                "PINNED_RECONSTRUCTORS=%d below floor %d; clamping to the floor",
                self.pinned_reconstructors,
                PIN_FLOOR,
            )
            self.pinned_reconstructors = PIN_FLOOR
        if self.idle_window_seconds < IDLE_WINDOW_FLOOR_S:
            logger.error(
                "GPU_IDLE_WINDOW_S=%d below floor %d; clamping to the floor",
                self.idle_window_seconds,
                IDLE_WINDOW_FLOOR_S,
            )
            self.idle_window_seconds = IDLE_WINDOW_FLOOR_S
        if self.poll_interval_seconds < POLL_INTERVAL_FLOOR_S:
            logger.error(
                "GPU_POLL_INTERVAL_S=%d below floor %d; clamping to the floor",
                self.poll_interval_seconds,
                POLL_INTERVAL_FLOOR_S,
            )
            self.poll_interval_seconds = POLL_INTERVAL_FLOOR_S
        if self.pinned_localizers > self.gpu_slots:
            logger.error(
                "PINNED_LOCALIZERS=%d exceeds GPU_SLOTS=%d; clamping to the slots",
                self.pinned_localizers,
                self.gpu_slots,
            )
            self.pinned_localizers = self.gpu_slots
        if self.pinned_localizers + self.pinned_reconstructors > self.gpu_slots:
            logger.error(
                "PINNED_LOCALIZERS=%d plus PINNED_RECONSTRUCTORS=%d exceeds GPU_SLOTS=%d; "
                "clamping the reconstructor pins to the remainder",
                self.pinned_localizers,
                self.pinned_reconstructors,
                self.gpu_slots,
            )
            self.pinned_reconstructors = self.gpu_slots - self.pinned_localizers
        return self
