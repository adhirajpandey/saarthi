"""Pytest configuration and fixtures."""

import copy
import json
import os
from pathlib import Path
import runpy
import socket
import tempfile
import sys
import types
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.main import app
import shared.settings as settings_module

_EXAMPLE_CONFIG_PATH = Path(__file__).resolve().parents[1] / "app" / "config" / "config.example.py"
_BASE_CONFIG = runpy.run_path(str(_EXAMPLE_CONFIG_PATH))["CONFIG"]


@pytest.fixture(autouse=True)
def side_effect_guard(monkeypatch):
    """Block real network/process side effects unless explicitly mocked by a test."""

    def _blocked_subprocess_run(*_args, **_kwargs):
        raise AssertionError(
            "Real subprocess execution is blocked in tests. "
            "Mock subprocess.run in the target module explicitly."
        )

    class _BlockedSmtpServer:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError(
                "Real SMTP is blocked in tests. "
                "Mock shared.notifications.email._SmtpServer explicitly."
            )

    monkeypatch.setattr("subprocess.run", _blocked_subprocess_run)
    def _blocked_whatsapp_socket(*_args, **_kwargs):
        raise AssertionError("Real WhatsApp socket access is blocked in tests")

    monkeypatch.setattr(
        "shared.notifications.whatsapp.socket",
        types.SimpleNamespace(
            AF_UNIX=socket.AF_UNIX,
            SOCK_STREAM=socket.SOCK_STREAM,
            socket=_blocked_whatsapp_socket,
        ),
    )
    monkeypatch.setattr("shared.notifications.email._SmtpServer", _BlockedSmtpServer)


@pytest.fixture(autouse=True)
def test_workspace() -> Path:
    """Create isolated per-test workspace and remove it entirely on teardown."""
    with tempfile.TemporaryDirectory(prefix="saarthi-tests-") as path:
        yield Path(path)


@pytest.fixture
def runtime_config(
    test_workspace: Path,
    monkeypatch,
) -> Callable[[dict[str, Any] | None], dict[str, Any]]:
    """Provide stable settings and allow per-test overrides."""
    env_path = test_workspace / ".env"
    env_path.write_text("", encoding="utf-8")
    mapping_path = test_workspace / "geofence_mapping.json"
    mapping_path.write_text(
        json.dumps(
            {
                "GEOFENCE_MAPPING": [
                    {
                        "name": "Home",
                        "latitude": 12.9716,
                        "longitude": 77.5946,
                        "radius_meters": 200,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(settings_module, "ENV_FILE", env_path)
    monkeypatch.setattr(settings_module, "CONFIG_MODULE_PATH", "tests.runtime_config")

    env_vars = {
        "ADMIN_TOKEN": "test-admin-token",
        "WHEREABOUTS_TOKEN": "test-whereabouts-token-0123456789",
        "MCP_PUBLIC_BASE_URL": "https://saarthi.example.com",
        "MCP_GITHUB_CLIENT_ID": "test-github-client-id",
        "MCP_GITHUB_CLIENT_SECRET": "test-github-client-secret",
        "MCP_GITHUB_ALLOWED_USER_ID": "87516052",
        "MCP_OAUTH_JWT_SIGNING_KEY": "test-oauth-signing-key",
        "MCP_STATIC_BEARER_TOKEN": "test-static-bearer-token",
        "CLOUDFLARE_API_TOKEN": "test-cloudflare-token",
        "GOOGLE_TASKS_CLIENT_ID": "test-google-client-id",
        "GOOGLE_TASKS_CLIENT_SECRET": "test-google-client-secret",
        "GOOGLE_TASKS_TOKEN_PATH": str(test_workspace / "google-tasks-token.json"),
        "NOTION_API_KEY": "test-notion-token",
        "NOTION_LINKS_DATABASE_URL": "https://www.notion.so/workspace/Links-11111111111111111111111111111111?pvs=4",
        "NOTION_WORK_ITEMS_DATABASE_URL": "https://www.notion.so/workspace/Work-Items-22222222222222222222222222222222?pvs=4",
        "NOTION_GREENHOUSE_EXPERIMENTS_DATABASE_URL": "https://www.notion.so/workspace/Greenhouse-44444444444444444444444444444444?pvs=4",
        "TRACKCROW_DB_URL": "postgres://trackcrow",
        "TRACKCROW_MCP_USER_UUID": "trackcrow-user-uuid",
        "SMTP_EMAIL": "smtp@example.com",
        "SMTP_APP_PASSWORD": "secret-password",
        "SMTP_HOST": "smtp.example.com",
        "SMTP_PORT": "465",
    }
    original_values = {key: os.environ.get(key) for key in env_vars}
    for key, value in env_vars.items():
        os.environ[key] = value

    def _configure(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = copy.deepcopy(_BASE_CONFIG)
        cfg["LOCATION_DB_PATH"] = str(test_workspace / "saarthi-test.db")
        cfg["GEOFENCE_MAPPING_PATH"] = str(mapping_path)
        cfg["PRIVATE_PLACES_PATH"] = str(test_workspace / "private_places.json")
        cfg["PLACE_NAMES_PATH"] = str(test_workspace / "place_names.tsv")
        cfg["WHATSAPP_ENABLED"] = False
        cfg["NOTIFICATION_EMAIL_RECIPIENT"] = "owner@example.com"
        if overrides:
            cfg.update(overrides)

        runtime_module = types.ModuleType("tests.runtime_config")
        runtime_module.CONFIG = cfg
        sys.modules["tests.runtime_config"] = runtime_module
        return cfg

    _configure()

    try:
        yield _configure
    finally:
        for key, original in original_values.items():
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original
        sys.modules.pop("tests.runtime_config", None)


@pytest.fixture(autouse=True)
def _default_runtime_config(runtime_config) -> None:
    runtime_config()


@pytest.fixture
def client(runtime_config) -> TestClient:
    """Return a TestClient with default runtime test config applied."""
    runtime_config()
    with TestClient(app) as test_client:
        yield test_client
