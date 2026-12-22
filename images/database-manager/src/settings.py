from __future__ import annotations

from functools import cached_property, lru_cache
from typing import Literal

from placeframe_common.boto_clients import create_secretsmanager_client
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    backend: Literal["aws", "docker"] = Field(
        default="docker",
        description="Deployment backend; aws requires the secret ARN and ECS cluster, docker requires the plaintext admin password.",
    )
    ecs_cluster_arn: str | None = Field(
        default=None, description="ECS cluster the aws backend operates on; required when backend is aws."
    )

    postgres_host: str = Field(description="Hostname of the Postgres server.")
    postgres_admin_user: str = Field(description="Postgres superuser name the manager connects as.")
    postgres_admin_password_plaintext: str | None = Field(
        default=None,
        validation_alias="POSTGRES_ADMIN_PASSWORD",
        description="Postgres superuser password; required when backend is docker.",
    )
    postgres_admin_password_secret_arn: str | None = Field(
        default=None,
        description="Secrets Manager ARN holding the admin password; required when backend is aws.",
    )

    @model_validator(mode="after")
    def _validate_backend(self) -> Settings:
        if self.backend == "aws":
            if not self.postgres_admin_password_secret_arn:
                raise ValueError("POSTGRES_ADMIN_PASSWORD_SECRET_ARN must be set when backend='aws'.")
            if not self.ecs_cluster_arn:
                raise ValueError("ecs_cluster_arn must be set when backend='aws'.")

        if self.backend == "docker":
            if not self.postgres_admin_password_plaintext:
                raise ValueError("POSTGRES_ADMIN_PASSWORD must be set when backend='docker'.")

        return self

    @cached_property
    def postgres_admin_password(self) -> str:
        if self.postgres_admin_password_plaintext:
            return self.postgres_admin_password_plaintext

        client = create_secretsmanager_client()
        assert self.postgres_admin_password_secret_arn is not None
        return client.get_secret_value(SecretId=self.postgres_admin_password_secret_arn)["SecretString"]


@lru_cache()
def get_settings() -> Settings:
    return Settings.model_validate({})
