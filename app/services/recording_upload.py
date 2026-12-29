"""Stream private watch audio into an existing recording directory."""

import hashlib
import os
import re
import stat
from collections.abc import AsyncIterable
from datetime import datetime
from pathlib import Path

from anyio import NamedTemporaryFile
from fastapi.concurrency import run_in_threadpool

from app.errors import AppError

MAX_BYTES = 128 * 1024 * 1024


def _validate_filename(filename: str) -> None:
    # The catalog uses the _W_ suffix and local stop time to infer source and start.
    match = re.fullmatch(r"Voice_[0-9a-f]{8}_W_([0-9]{8}_[0-9]{6})\.m4a", filename)
    if match:
        try:
            datetime.strptime(match[1], "%Y%m%d_%H%M%S")
            return
        except ValueError:
            pass
    raise AppError(400, "invalid_filename", "Expected a watch recording filename")


def _check_size(size: int) -> None:
    if size > MAX_BYTES:
        raise AppError(413, "recording_too_large", "Recording exceeds the size limit")


def _matches(path: Path, checksum: str) -> bool:
    if not stat.S_ISREG(path.lstat().st_mode):
        return False
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW)) as f:
        return hashlib.file_digest(f, "sha256").hexdigest() == checksum


def _publish(fd: int, staged: str, target: Path, checksum: str) -> bool:
    # A container running as root must leave the private file readable by the
    # recording directory's owner, who runs the indexing and transcription jobs.
    if os.geteuid() == 0:
        owner = target.parent.stat()
        os.fchown(fd, owner.st_uid, owner.st_gid)
    os.fsync(fd)
    # A hard link publishes the complete file atomically without replacing a
    # competing upload. An identical retry must also confirm directory durability.
    try:
        os.link(staged, target)
        created = True
    except FileExistsError:
        if not _matches(target, checksum):
            raise AppError(409, "recording_conflict", "Recording name is in use") from None
        created = False

    directory_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return created


async def save_recording(
    directory: Path,
    filename: str,
    checksum: str,
    chunks: AsyncIterable[bytes],
    content_length: str | None,
) -> bool:
    """Return true for a new file and false for an identical retry."""
    _validate_filename(filename)
    if not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise AppError(400, "invalid_checksum", "Expected a SHA-256 digest")
    expected = None
    if content_length is not None:
        if not re.fullmatch(r"[0-9]{1,20}", content_length):
            raise AppError(400, "invalid_length", "Invalid content length")
        expected = int(content_length)
        _check_size(expected)

    digest = hashlib.sha256()
    size = 0
    header = bytearray()
    async with NamedTemporaryFile(dir=directory, prefix=".upload-", suffix=".tmp") as tmp:
        async for chunk in chunks:
            size += len(chunk)
            _check_size(size)
            header.extend(chunk[: 8 - len(header)])
            digest.update(chunk)
            await tmp.write(chunk)
        if expected is not None and size != expected:
            raise AppError(400, "invalid_length", "Incomplete recording")
        if header[4:] != b"ftyp":
            raise AppError(400, "invalid_recording", "Expected an MP4 file header")
        if digest.hexdigest() != checksum:
            raise AppError(400, "checksum_mismatch", "Recording checksum mismatch")
        await tmp.flush()
        return await run_in_threadpool(_publish, tmp.fileno(), tmp.name, directory / filename, checksum)
