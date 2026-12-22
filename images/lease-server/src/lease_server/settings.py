from functools import lru_cache
from os import environ

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    postgres_host: str = Field(description="Hostname of the Postgres server.")
    database_name: str = Field(description="Database name the lease-server connects to.")
    database_orchestration_user: str = Field(description="Username the lease-server connects as.")
    database_orchestration_user_password: str = Field(description="Password of the orchestration database user.")

    lease_timeout_s: int = Field(
        default=1800,
        description="Seconds a lease lives before the reaper reclaims it; must stay at least 3x LEASE_HEARTBEAT_CADENCE_S.",
    )
    lease_heartbeat_cadence_s: int = Field(
        default=60, description="Seconds between the heartbeats a worker sends to hold its lease."
    )

    @model_validator(mode="after")
    def check_lease_timeout_covers_heartbeats(self):
        if self.lease_timeout_s < 3 * self.lease_heartbeat_cadence_s:
            raise ValueError(
                f"LEASE_TIMEOUT_S ({self.lease_timeout_s}) must be at least 3 x LEASE_HEARTBEAT_CADENCE_S "
                f"({self.lease_heartbeat_cadence_s}), so a lapsed worker is reaped only after it missed "
                "several heartbeat chances, not one."
            )

        return self


@lru_cache()
def get_settings() -> Settings:
    if environ.get("CODEGEN"):
        return Settings.model_construct()

    return Settings.model_validate({})
