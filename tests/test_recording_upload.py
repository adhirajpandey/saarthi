"""Watch uploads use only the test workspace and synthetic bytes."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
import stat

import pytest
from fastapi.testclient import TestClient

from app.errors import AppError
from app.main import create_app
from app.services import recording_upload
from scripts.transcribe_recordings import main

TOKEN = "test-watch-recordings-token-123456789"
URL = "/recordings/upload"
NAME = "Voice_1234abcd_W_20261228_235959.m4a"
AUDIO = b"\x00\x00\x00\x18ftypM4A " + b"\0" * 12
SHA = hashlib.sha256(AUDIO).hexdigest()
HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Content-Type": "audio/mp4",
    "X-Recording-Filename": NAME,
    "X-Content-SHA256": SHA,
}


@pytest.fixture
def watch(monkeypatch, tmp_path):
    monkeypatch.setenv("WATCH_RECORDINGS_TOKEN", TOKEN)
    monkeypatch.setenv("WATCH_RECORDINGS_DIR", str(tmp_path))
    with TestClient(create_app()) as client:
        yield client


def test_disabled_by_default(client):
    result = client.post(URL, headers=HEADERS, content=AUDIO)
    assert result.status_code == 503
    assert result.json()["error"]["code"] == "uploads_disabled"


def test_scoped_token_only(watch, tmp_path):
    for token in ("", "Bearer wrong", "Bearer test-admin-token", "Bearer test-whereabouts-token-0123456789"):
        response = watch.post(URL, headers={"Authorization": token}, content=AUDIO)
        assert response.status_code == 401
    assert watch.get("/me/whereabouts", headers=HEADERS).status_code == 401
    assert watch.post("/me/location", headers=HEADERS, json={}).status_code == 401
    assert not list(tmp_path.iterdir())


def test_store_then_retry_does_not_rewrite(watch, tmp_path):
    path = tmp_path / NAME
    result = watch.post(URL, headers=HEADERS, content=AUDIO)
    assert result.status_code == 201
    assert result.json() == {"filename": NAME, "sha256": SHA}
    assert path.read_bytes() == AUDIO
    original = path.stat()
    assert stat.S_IMODE(original.st_mode) == 0o600

    retry = watch.post(URL, headers=HEADERS, content=AUDIO)
    assert retry.status_code == 200
    assert retry.json() == result.json()
    assert path.stat().st_ino == original.st_ino
    assert path.stat().st_mtime_ns == original.st_mtime_ns
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("filename", [
    "../" + NAME, "/" + NAME, "." + NAME, "Voice.m4a", NAME + ".tmp",
    NAME.replace("235959", "256000"), NAME.replace("20261228", "20260229"),
])
def test_reject_unsafe_or_unindexable_name(watch, tmp_path, filename):
    headers = HEADERS | {"X-Recording-Filename": filename}
    result = watch.post(URL, headers=headers, content=AUDIO)
    assert result.status_code == 400
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("overrides, body, status", [
    ({"Content-Type": "text/plain"}, AUDIO, 415),
    ({"X-Content-SHA256": "invalid"}, AUDIO, 400),
    ({"X-Content-SHA256": "0" * 64}, AUDIO, 400),
    ({"Content-Length": str(recording_upload.MAX_BYTES + 1)}, AUDIO, 413),
    ({"Content-Length": "not-a-number"}, AUDIO, 400),
    ({"Content-Length": "3"}, AUDIO, 400),
    ({"X-Content-SHA256": hashlib.sha256(b"").hexdigest()}, b"", 400),
    ({"X-Content-SHA256": hashlib.sha256(b"invalid audio").hexdigest()}, b"invalid audio", 400),
])
def test_reject_invalid_upload(watch, tmp_path, overrides, body, status):
    result = watch.post(URL, headers=HEADERS | overrides, content=body)
    assert result.status_code == status
    assert not list(tmp_path.iterdir())


def test_existing_and_symlink_targets_are_never_replaced(watch, tmp_path):
    path = tmp_path / NAME
    path.write_bytes(b"earlier recording")
    assert watch.post(URL, headers=HEADERS, content=AUDIO).status_code == 409
    assert path.read_bytes() == b"earlier recording"
    path.unlink()
    other = tmp_path / "other"
    other.write_bytes(AUDIO)
    path.symlink_to(other)
    assert watch.post(URL, headers=HEADERS, content=AUDIO).status_code == 409
    assert path.is_symlink()
    assert other.read_bytes() == AUDIO


def test_concurrent_writers_publish_exactly_once(watch, tmp_path):
    def send(body):
        headers = HEADERS | {"X-Content-SHA256": hashlib.sha256(body).hexdigest()}
        return watch.post(URL, headers=headers, content=body).status_code

    bodies = [AUDIO, AUDIO + b"other"] * 3
    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(send, bodies))
    assert sorted(statuses) == [200, 200, 201, 409, 409, 409]
    assert (tmp_path / NAME).read_bytes() == bodies[statuses.index(201)]
    assert list(tmp_path.iterdir()) == [tmp_path / NAME]


def test_incomplete_stream_never_enters_inventory(tmp_path, monkeypatch):
    settings = main.Settings(tmp_path, tmp_path / "out", {tmp_path: ("watch", "test")}, 0)

    async def chunks():
        yield AUDIO[:3]
        assert not list(main.inventory(settings))
        yield AUDIO[3:]

    def upload():
        return asyncio.run(recording_upload.save_recording(tmp_path, NAME, SHA, chunks(), None))

    monkeypatch.setattr(recording_upload, "MAX_BYTES", len(AUDIO) - 1)
    with pytest.raises(AppError) as error:
        upload()
    assert error.value.status_code == 413
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(recording_upload, "MAX_BYTES", len(AUDIO))
    assert upload() is True
    assert [path for path, *_ in main.inventory(settings)] == [tmp_path / NAME]


def test_disconnect_cleans_up_staging(tmp_path):
    async def interrupted():
        yield AUDIO
        raise ConnectionError("upload interrupted")

    with pytest.raises(ConnectionError):
        asyncio.run(recording_upload.save_recording(tmp_path, NAME, SHA, interrupted(), None))
    assert not list(tmp_path.iterdir())


def test_missing_mount_is_not_created(watch, tmp_path):
    tmp_path.rmdir()
    result = watch.post(URL, headers=HEADERS, content=AUDIO)
    assert result.status_code == 503
    assert str(tmp_path) not in result.text
    assert not tmp_path.exists()


def test_directory_sync_failure_requires_retry(watch, tmp_path, monkeypatch):
    fsync = os.fsync

    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync failed")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    for _ in range(2):
        assert watch.post(URL, headers=HEADERS, content=AUDIO).status_code == 503
    assert (tmp_path / NAME).read_bytes() == AUDIO
    monkeypatch.setattr(os, "fsync", fsync)
    assert watch.post(URL, headers=HEADERS, content=AUDIO).status_code == 200
