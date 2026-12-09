from functools import lru_cache
from os import environ

from pydantic import AnyHttpUrl, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_parse_none_str="")

    public_url: AnyHttpUrl = Field(
        description="Public base URL of the deployment; OIDC mode refuses a cleartext http URL."
    )

    auth_issuer_url: AnyHttpUrl | None = Field(
        default=None,
        description="OIDC issuer URL; setting it switches the API to OIDC mode and requires the other AUTH endpoints.",
    )
    auth_jwks_url: AnyHttpUrl | None = Field(
        default=None,
        description="JWKS endpoint the API fetches token-signing keys from; required in OIDC mode, forbidden in anonymous mode.",
    )
    auth_authorization_endpoint: AnyHttpUrl | None = Field(
        default=None,
        description="Authorization endpoint the API advertises to clients; required in OIDC mode, forbidden in anonymous mode.",
    )
    auth_token_endpoint: AnyHttpUrl | None = Field(
        default=None,
        description="Token endpoint the API advertises to clients; required in OIDC mode, forbidden in anonymous mode.",
    )
    auth_audience: str | None = Field(
        default=None, description="Access-token audience the API validates; defaults to placeframe-api in OIDC mode."
    )

    postgres_host: str = Field(description="Hostname of the Postgres server.")
    database_name: str = Field(description="Database name the API connects to.")
    database_api_user: str = Field(description="Username of the API's own database sessions.")
    database_api_user_password: str = Field(description="Password of the API's own database user.")
    database_auth_user: str = Field(description="Username of the API's auth-broker database sessions.")
    database_auth_user_password: str = Field(description="Password of the API's auth-broker database user.")
    database_orchestration_user: str = Field(description="Username of the API's orchestration database sessions.")
    database_orchestration_user_password: str = Field(description="Password of the API's orchestration database user.")

    s3_endpoint_url: AnyHttpUrl | None = Field(
        default=None, description="S3 endpoint URL; setting it requires S3_ACCESS_KEY and S3_SECRET_KEY."
    )
    s3_access_key: str | None = Field(default=None, description="S3 access key; required when S3_ENDPOINT_URL is set.")
    s3_secret_key: str | None = Field(default=None, description="S3 secret key; required when S3_ENDPOINT_URL is set.")

    localizer_router_managed: bool = Field(
        default=False,
        description="Whether the gpu-orchestrator manages the localizer; unmanaged modes query the router address directly.",
    )
    localizer_router_address: AnyHttpUrl = Field(
        description="Address the API resolves the localizer through; the gpu-orchestrator in managed mode, the localizer itself otherwise."
    )
    lease_server_url: AnyHttpUrl = Field(
        description="Base URL of the lease-server the API queues reconstruction jobs through."
    )
    loki_url: AnyHttpUrl = Field(description="Loki endpoint URL the API's logging targets.")

    reconstructions_bucket: str = Field(description="S3 bucket holding reconstruction artifacts.")
    captures_bucket: str = Field(description="S3 bucket holding raw capture uploads.")

    @model_validator(mode="after")
    def check_storage_config(self):
        using_s3 = self.s3_endpoint_url is not None
        creds_provided = self.s3_access_key and self.s3_secret_key

        if using_s3 and not creds_provided:
            raise ValueError("S3_ACCESS_KEY and S3_SECRET_KEY are required when S3_ENDPOINT_URL is set.")

        return self

    @model_validator(mode="after")
    def check_auth_config(self):
        if self.auth_issuer_url is None:
            present = [
                name
                for name, value in (
                    ("auth_jwks_url", self.auth_jwks_url),
                    ("auth_authorization_endpoint", self.auth_authorization_endpoint),
                    ("auth_token_endpoint", self.auth_token_endpoint),
                )
                if value is not None
            ]
            if present:
                raise ValueError(f"AUTH_ISSUER_URL is unset (anonymous mode) but endpoint URLs are set: {present}")

            return self

        missing = [
            name
            for name, value in (
                ("auth_jwks_url", self.auth_jwks_url),
                ("auth_authorization_endpoint", self.auth_authorization_endpoint),
                ("auth_token_endpoint", self.auth_token_endpoint),
            )
            if value is None
        ]
        if missing:
            raise ValueError(f"AUTH_ISSUER_URL is set (OIDC mode) and requires: {missing}")

        if self.public_url.scheme == "http":
            raise ValueError(
                "AUTH_ISSUER_URL is set but PUBLIC_URL is cleartext http; OAuth must not travel unencrypted."
            )

        self.auth_audience = self.auth_audience or "placeframe-api"

        return self


@lru_cache()
def get_settings() -> Settings:
    if environ.get("CODEGEN"):
        return Settings.model_construct()

    return Settings.model_validate({})
