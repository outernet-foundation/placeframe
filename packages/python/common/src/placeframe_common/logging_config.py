from __future__ import annotations

from pathlib import Path

from logger_conf.config import configure_logging as _configure_logging

_configured_service: str | None = None


def configure_logging(
    service_name: str,
    *,
    instance_id: str | None = None,
    log_file_path: Path | None = None,
    uvicorn_logger_handlers: bool = False,
) -> Path | None:
    global _configured_service
    if _configured_service is not None:
        return None
    resolved = _configure_logging(
        service_name,
        service_namespace="placeframe",
        instance_id=instance_id,
        log_file_path=log_file_path,
        uvicorn_logger_handlers=uvicorn_logger_handlers,
    )
    _configured_service = service_name
    return resolved
