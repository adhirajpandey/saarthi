"""Authenticated raw audio uploads."""

import logging
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, Response

from app.api.schemas import RecordingReceipt
from app.dependencies.auth import require_watch_recordings_token
from app.errors import AppError
from app.services.recording_upload import save_recording

router = APIRouter(prefix="/recordings", tags=["Recordings"])
logger = logging.getLogger(__name__)


@router.post(
    "/upload",
    status_code=201,
    responses={200: {"model": RecordingReceipt, "description": "Already stored"}},
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"audio/mp4": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def upload_recording(
    request: Request,
    response: Response,
    directory: Annotated[Path, Depends(require_watch_recordings_token)],
    x_recording_filename: Annotated[str, Header()],
    x_content_sha256: Annotated[str, Header()],
) -> RecordingReceipt:
    """Accept one M4A recording. Repeat the same name and checksum to retry."""
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "audio/mp4":
        raise AppError(415, "unsupported_media_type", "Expected audio/mp4")

    try:
        created = await save_recording(
            directory,
            x_recording_filename,
            x_content_sha256,
            request.stream(),
            request.headers.get("content-length"),
        )
    except OSError as exc:
        logger.error("Recording storage failure (errno %s)", exc.errno)
        raise AppError(503, "storage_unavailable", "Could not store recording") from None

    if not created:
        response.status_code = 200
    return RecordingReceipt(filename=x_recording_filename, sha256=x_content_sha256)
