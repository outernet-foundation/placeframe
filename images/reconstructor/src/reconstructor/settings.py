from functools import lru_cache

from pydantic import AnyHttpUrl, Field, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    lease_server_url: AnyHttpUrl = Field()
    lease_heartbeat_cadence_s: int = 60
    s3_endpoint_url: AnyHttpUrl | None = None
    s3_access_key: str | None = None
    s3_secret_key: str | None = None
    captures_bucket: str = Field()
    reconstructions_bucket: str = Field()

    @model_validator(mode="after")
    def check_storage_config(self):
        # Refuse an S3 endpoint without both credentials
        using_s3 = self.s3_endpoint_url is not None
        creds_provided = self.s3_access_key and self.s3_secret_key
        if using_s3 and not creds_provided:
            raise ValueError("S3_ACCESS_KEY and S3_SECRET_KEY are required when S3_ENDPOINT_URL is set.")
        return self


@lru_cache()
def get_settings() -> Settings:
    return Settings.model_validate({})
