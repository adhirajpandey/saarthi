"""Authentication dependencies."""

import logging
import secrets
from pathlib import Path
from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.dependencies.config import get_settings
from app.errors import AppError
from shared.settings import ApiSettings


http_bearer = HTTPBearer(auto_error=False)
logger = logging.getLogger(__name__)


async def require_admin_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(http_bearer)],
    settings: Annotated[ApiSettings, Depends(get_settings)],
) -> str:
    """Dependency that validates the admin token."""
    if credentials is None:
        raise AppError(status_code=401, code="unauthorized", message="Missing bearer token")

    if not secrets.compare_digest(credentials.credentials, settings.admin_token):
        logger.warning("Invalid admin token provided")
        raise AppError(status_code=401, code="unauthorized", message="Invalid admin token")

    return "admin"


async def require_whereabouts_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(http_bearer)],
    settings: Annotated[ApiSettings, Depends(get_settings)],
) -> str:
    """Validate the read-only token, which opens the whereabouts lookup and nothing else."""
    if credentials is None:
        raise AppError(status_code=401, code="unauthorized", message="Missing bearer token")

    if not secrets.compare_digest(credentials.credentials, settings.whereabouts_token):
        logger.warning("Invalid whereabouts token provided")
        raise AppError(status_code=401, code="unauthorized", message="Invalid whereabouts token")

    return "whereabouts"


async def require_watch_recordings_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(http_bearer)],
    settings: Annotated[ApiSettings, Depends(get_settings)],
) -> Path:
    """Return the configured destination only to the upload-only bearer."""
    token = settings.watch_recordings_token
    if not token or settings.watch_recordings_dir is None:
        raise AppError(503, "uploads_disabled", "Recording uploads are disabled")
    if credentials is None or not secrets.compare_digest(
        credentials.credentials.encode(), token.encode()
    ):
        raise AppError(401, "unauthorized", "Missing or invalid upload token")
    return settings.watch_recordings_dir
