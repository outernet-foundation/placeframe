from typing import Literal

from litestar import Router, get
from pydantic import BaseModel

from ..settings import get_settings


class ServerInfo(BaseModel):
    auth_mode: Literal["keycloak", "disabled"]
    issuer_url: str | None = None
    auth_url: str | None = None
    token_url: str | None = None
    audience: str | None = None


@get("")
async def get_server_info() -> ServerInfo:
    settings = get_settings()
    if settings.auth_issuer_url is None:
        return ServerInfo(auth_mode="disabled")

    return ServerInfo(
        auth_mode="keycloak",
        issuer_url=str(settings.auth_issuer_url),
        auth_url=str(settings.auth_authorization_endpoint),
        token_url=str(settings.auth_token_endpoint),
        audience=settings.auth_audience,
    )


router = Router("/server-info", tags=["Server Info"], route_handlers=[get_server_info])
