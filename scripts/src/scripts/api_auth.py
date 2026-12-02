from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from os import environ
from pathlib import Path
from typing import cast

import yaml
from httpx import AsyncClient
from pydantic import TypeAdapter

from placeframe_api_client import ApiClient, Configuration, DefaultApi, ServerInfo

VALUES_FILE = Path("boatyard.values.yaml")
_VALUES_DOCUMENT = TypeAdapter(dict[str, object])


@asynccontextmanager
async def authenticated_api_client(backend_url: str | None = None) -> AsyncGenerator[DefaultApi]:
    # If a backend_url is given it wins over PUBLIC_URL and boatyard.values.yaml
    public_url = backend_url or read_public_url()
    headers = await authentication_headers(public_url)
    async with ApiClient(Configuration(host=public_url)) as api_client:
        # The generated client emits empty _auth_settings on every method and
        # Configuration(access_token=...) has no effect, so auth rides the default headers
        cast(dict[str, str], api_client.default_headers).update(headers)
        yield DefaultApi(api_client)


@asynccontextmanager
async def authenticated_http_client(backend_url: str | None = None) -> AsyncGenerator[AsyncClient]:
    # Serves consumers that stream payloads or read a payload the generated client cannot parse
    public_url = backend_url or read_public_url()
    headers = await authentication_headers(public_url)
    async with AsyncClient(base_url=public_url, headers=headers) as http:
        yield http


async def authentication_headers(public_url: str) -> dict[str, str]:
    # The unauthenticated /server-info reports how the backend wants to be addressed: a Keycloak
    # bearer token under keycloak mode, or no header under disabled mode
    async with AsyncClient(base_url=public_url) as http:
        server_info_response = await http.get("/server-info")
        server_info_response.raise_for_status()
        server_info = ServerInfo.model_validate(server_info_response.json())

    if server_info.auth_mode != "keycloak":
        return {}
    return {"Authorization": f"Bearer {await _fetch_keycloak_token(server_info)}"}


def read_public_url() -> str:
    public_url = environ.get("PUBLIC_URL")
    if not public_url:
        document = _VALUES_DOCUMENT.validate_python(yaml.safe_load(_find_values_file().read_text(encoding="utf-8")))
        public_url = str(document.get("public_url") or document.get("PUBLIC_URL") or "")
        if not public_url:
            host = str(document.get("public_host") or "")
            scheme = str(document.get("public_scheme") or "")
            if host and scheme:
                public_url = f"{scheme}://{host}"

    if not public_url:
        raise RuntimeError("PUBLIC_URL not found in environment or boatyard.values.yaml")
    return public_url


def _find_values_file() -> Path:
    for directory in (Path.cwd(), *Path.cwd().parents):
        candidate = directory / VALUES_FILE
        if candidate.is_file():
            return candidate
    raise RuntimeError("No boatyard.values.yaml found in the current directory or any parent; run from inside the repo")


async def _fetch_keycloak_token(server_info: ServerInfo) -> str:
    if not server_info.token_url or not server_info.audience:
        raise RuntimeError("Keycloak backend did not report token_url and audience in /server-info")

    async with AsyncClient() as http:
        response = await http.post(
            server_info.token_url,
            data={
                "grant_type": "password",
                "client_id": server_info.audience,
                "username": "user",
                "password": "password",
            },
        )
        response.raise_for_status()
    return response.json()["access_token"]
