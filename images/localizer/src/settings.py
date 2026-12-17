from functools import lru_cache
from os import environ

from pydantic import AnyHttpUrl, Field, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    s3_endpoint_url: AnyHttpUrl | None = Field(
        default=None, description="S3 endpoint URL; setting it requires S3_ACCESS_KEY and S3_SECRET_KEY."
    )
    s3_access_key: str | None = Field(default=None, description="S3 access key; required when S3_ENDPOINT_URL is set.")
    s3_secret_key: str | None = Field(default=None, description="S3 secret key; required when S3_ENDPOINT_URL is set.")

    reconstructions_bucket: str = Field(description="S3 bucket the localizer loads reconstruction maps from.")

    state_bundle_max_bytes: int = Field(
        default=262144, description="Maximum decoded byte length of a round-tripped tracked-state bundle."
    )
    max_hypotheses: int = Field(
        default=8, description="Maximum hypothesis count in a decoded tracked-state bundle's tracker."
    )
    max_correspondence_pairs: int = Field(
        default=2000, description="Maximum 2D-3D correspondence-pair count in a decoded tracked-state bundle."
    )

    @model_validator(mode="after")
    def check_storage_config(self):
        using_s3 = self.s3_endpoint_url is not None
        creds_provided = self.s3_access_key and self.s3_secret_key

        if using_s3 and not creds_provided:
            raise ValueError("S3_ACCESS_KEY and S3_SECRET_KEY are required when S3_ENDPOINT_URL is set.")
        return self


@lru_cache()
def get_settings() -> Settings:
    if environ.get("CODEGEN"):
        return Settings.model_construct()

    return Settings.model_validate({})
