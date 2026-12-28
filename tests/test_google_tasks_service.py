"""Tests for Google Tasks service helpers."""

from __future__ import annotations

import json
from pathlib import Path

import httplib2
import pytest
from googleapiclient.errors import HttpError

from app.services.google_tasks import client as google_tasks_client
from app.services.google_tasks.client import (
    TASKS_SCOPE,
    GoogleTasksApiError,
    _load_credentials,
    _normalize_task,
    _run_headless_oauth_flow,
    create_task,
    delete_task,
    get_task,
    list_tasklists,
    list_tasks,
    run_oauth_bootstrap,
)
from shared.settings import get_google_tasks_settings


class _FakeExecute:
    def __init__(self, payload):
        self._payload = payload

    def execute(self):
        return self._payload


class _FakeTasklistsResource:
    def __init__(self, items):
        self.items = items
        self.calls: list[dict[str, object]] = []

    def list(self, **kwargs):
        self.calls.append(kwargs)
        return _FakeExecute({"items": self.items, "nextPageToken": "next-token"})

    def get(self, **kwargs):
        self.calls.append(kwargs)
        for item in self.items:
            if item.get("id") == kwargs.get("tasklist"):
                return _FakeExecute(item)
        raise _http_error(404, "Not Found", "notFound")


class _FakeTasksResource:
    def __init__(self, items=None, item=None):
        self.items = items or []
        self.item = item or {}
        self.list_calls: list[dict[str, object]] = []
        self.get_calls: list[dict[str, object]] = []

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        return _FakeExecute({"items": self.items, "nextPageToken": "task-token"})

    def get(self, **kwargs):
        self.get_calls.append(kwargs)
        return _FakeExecute(self.item)


class _FakeService:
    def __init__(self, tasklists_resource, tasks_resource):
        self._tasklists_resource = tasklists_resource
        self._tasks_resource = tasks_resource
        self.closed = False

    def tasklists(self):
        return self._tasklists_resource

    def tasks(self):
        return self._tasks_resource

    def close(self) -> None:
        self.closed = True


class _FakeCredentials:
    def __init__(self, token_json: str) -> None:
        self.valid = True
        self.expired = False
        self.refresh_token = "refresh-token"
        self._token_json = token_json

    def to_json(self) -> str:
        return self._token_json


def test_list_tasklists_normalizes_response(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasklists_resource = _FakeTasklistsResource(
        [
            {
                "id": "list-1",
                "title": "Personal",
                "updated": "2026-06-01T00:00:00.000Z",
                "selfLink": "https://example.com/list-1",
            }
        ]
    )
    service = _FakeService(tasklists_resource, _FakeTasksResource())

    monkeypatch.setattr(
        "app.services.google_tasks.client._build_tasks_service",
        lambda _settings: service,
    )

    result = list_tasklists(settings=settings, max_results=5)

    assert result["success"] is True
    assert result["count"] == 1
    assert result["filters"] == {"page_token": None, "max_results": 5}
    assert result["next_page_token"] == "next-token"
    assert result["tasklists"][0]["self_link"] == "https://example.com/list-1"
    assert tasklists_resource.calls[0] == {"maxResults": 5}
    assert service.closed is True


def test_list_tasks_resolves_tasklist_title_and_normalizes_response(
    monkeypatch, runtime_config
) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasklists_resource = _FakeTasklistsResource([{"id": "list-1", "title": "Personal"}])
    tasks_resource = _FakeTasksResource(
        items=[
            {
                "id": "task-1",
                "title": "Buy milk",
                "status": "needsAction",
                "notes": "2 liters",
                "due": "2026-06-14T00:00:00.000Z",
                "completed": None,
                "updated": "2026-06-13T00:00:00.000Z",
                "deleted": False,
                "hidden": False,
                "parent": "parent-1",
                "position": "0001",
                "webViewLink": "https://tasks.google.com/task-1",
                "selfLink": "https://example.com/task-1",
                "links": [{"type": "email", "link": "mailto:test@example.com"}],
                "assignmentInfo": {"surfaceType": "DOCS"},
            }
        ]
    )
    service = _FakeService(tasklists_resource, tasks_resource)

    monkeypatch.setattr(
        "app.services.google_tasks.client._build_tasks_service",
        lambda _settings: service,
    )

    result = list_tasks(
        settings=settings,
        tasklist_title="Personal",
        max_results=5,
        show_completed=False,
        show_hidden=True,
        show_deleted=True,
        show_assigned=True,
    )

    assert result["success"] is True
    assert result["count"] == 1
    assert result["filters"]["tasklist_id"] == "list-1"
    assert result["filters"]["tasklist_title"] == "Personal"
    assert result["next_page_token"] == "task-token"
    assert result["tasks"][0]["web_view_link"] == "https://tasks.google.com/task-1"
    assert result["tasks"][0]["assignment_info"] == {"surfaceType": "DOCS"}
    assert tasks_resource.list_calls[0] == {
        "tasklist": "list-1",
        "maxResults": 5,
        "showCompleted": False,
        "showHidden": True,
        "showDeleted": True,
        "showAssigned": True,
    }
    assert service.closed is True


def test_get_task_uses_tasklist_id_without_lookup(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _FakeTasksResource(
        item={
            "id": "task-1",
            "title": "Buy milk",
            "status": "completed",
            "selfLink": "https://example.com/task-1",
        }
    )
    service = _FakeService(_FakeTasklistsResource([]), tasks_resource)

    monkeypatch.setattr(
        "app.services.google_tasks.client._build_tasks_service",
        lambda _settings: service,
    )

    result = get_task(settings=settings, task_id="task-1", tasklist_id="list-1")

    assert result["success"] is True
    assert result["task"]["id"] == "task-1"
    assert tasks_resource.get_calls[0] == {"tasklist": "list-1", "task": "task-1"}
    assert service.closed is True


def test_list_tasks_requires_exactly_one_tasklist_selector(runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()

    with pytest.raises(ValueError, match="exactly one of tasklist_id or tasklist_title"):
        list_tasks(settings=settings, tasklist_id="list-1", tasklist_title="Personal")


def test_get_task_requires_task_id(runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()

    with pytest.raises(ValueError, match="task_id is required"):
        get_task(settings=settings, task_id=" ", tasklist_id="list-1")


def test_list_tasks_raises_for_missing_tasklist_title(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    service = _FakeService(_FakeTasklistsResource([]), _FakeTasksResource())

    monkeypatch.setattr(
        "app.services.google_tasks.client._build_tasks_service",
        lambda _settings: service,
    )

    with pytest.raises(GoogleTasksApiError, match="Task list not found: Personal"):
        list_tasks(settings=settings, tasklist_title="Personal")


def test_list_tasks_raises_for_ambiguous_tasklist_title(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    service = _FakeService(
        _FakeTasklistsResource(
            [{"id": "list-1", "title": "Personal"}, {"id": "list-2", "title": "Personal"}]
        ),
        _FakeTasksResource(),
    )

    monkeypatch.setattr(
        "app.services.google_tasks.client._build_tasks_service",
        lambda _settings: service,
    )

    with pytest.raises(GoogleTasksApiError, match="Multiple task lists matched: Personal"):
        list_tasks(settings=settings, tasklist_title="Personal")


def test_list_tasklists_wraps_google_api_errors(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()

    def _raise(_settings):
        raise RuntimeError("google boom")

    monkeypatch.setattr("app.services.google_tasks.client._build_tasks_service", _raise)

    with pytest.raises(GoogleTasksApiError, match="google boom"):
        list_tasklists(settings=settings)


def test_list_tasklists_raises_for_missing_token_file(monkeypatch, runtime_config, test_workspace: Path) -> None:
    runtime_config()
    token_path = test_workspace / "missing-token.json"
    monkeypatch.setenv("GOOGLE_TASKS_TOKEN_PATH", str(token_path))
    settings = get_google_tasks_settings()

    with pytest.raises(GoogleTasksApiError, match="Google Tasks token file not found"):
        list_tasklists(settings=settings)


def test_run_oauth_bootstrap_writes_token_file_atomically(
    monkeypatch, runtime_config, test_workspace: Path
) -> None:
    runtime_config()
    token_path = test_workspace / "google-token.json"
    monkeypatch.setenv("GOOGLE_TASKS_TOKEN_PATH", str(token_path))
    settings = get_google_tasks_settings()
    credentials = _FakeCredentials(
        json.dumps(
            {
                "token": "access-token",
                "refresh_token": "refresh-token",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "test-google-client-id",
                "client_secret": "test-google-client-secret",
                "scopes": ["https://www.googleapis.com/auth/tasks"],
            }
        )
    )

    monkeypatch.setattr(
        "app.services.google_tasks.client._run_local_oauth_flow",
        lambda _settings: credentials,
    )

    result = run_oauth_bootstrap(settings=settings)

    assert result == token_path
    assert json.loads(token_path.read_text(encoding="utf-8"))["refresh_token"] == "refresh-token"
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert list(test_workspace.glob("google-token.json.*.tmp")) == []


def test_token_rewrite_tightens_mode_and_keeps_owner(monkeypatch, test_workspace: Path) -> None:
    token_path = test_workspace / "google-token.json"
    token_path.write_text("{}", encoding="utf-8")
    token_path.chmod(0o644)
    owner = token_path.stat()
    chowned: list[tuple[int, int]] = []
    monkeypatch.setattr(google_tasks_client.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        google_tasks_client.os, "chown", lambda _path, uid, gid: chowned.append((uid, gid))
    )

    google_tasks_client._write_token_file(token_path, '{"token":"new"}')

    assert token_path.read_text(encoding="utf-8") == '{"token":"new"}'
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert chowned == [(owner.st_uid, owner.st_gid)]


def test_token_rewrite_as_ordinary_user_does_not_change_owner(
    monkeypatch, test_workspace: Path
) -> None:
    token_path = test_workspace / "google-token.json"
    token_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(google_tasks_client.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        google_tasks_client.os, "chown", lambda *_args: pytest.fail("chown needs root")
    )

    google_tasks_client._write_token_file(token_path, "{}")

    assert token_path.stat().st_mode & 0o777 == 0o600


def test_run_oauth_bootstrap_preserves_existing_token_file_on_failure(
    monkeypatch, runtime_config, test_workspace: Path
) -> None:
    runtime_config()
    token_path = test_workspace / "google-token.json"
    token_path.write_text('{"refresh_token":"existing"}', encoding="utf-8")
    monkeypatch.setenv("GOOGLE_TASKS_TOKEN_PATH", str(token_path))
    settings = get_google_tasks_settings()

    monkeypatch.setattr(
        "app.services.google_tasks.client._run_local_oauth_flow",
        lambda _settings: (_ for _ in ()).throw(RuntimeError("oauth failed")),
    )

    with pytest.raises(RuntimeError, match="oauth failed"):
        run_oauth_bootstrap(settings=settings)

    assert json.loads(token_path.read_text(encoding="utf-8"))["refresh_token"] == "existing"


def test_run_oauth_bootstrap_headless_writes_token_file(
    monkeypatch, runtime_config, test_workspace: Path
) -> None:
    runtime_config()
    token_path = test_workspace / "google-token.json"
    monkeypatch.setenv("GOOGLE_TASKS_TOKEN_PATH", str(token_path))
    settings = get_google_tasks_settings()
    credentials = _FakeCredentials(
        json.dumps(
            {
                "token": "access-token",
                "refresh_token": "refresh-token",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "test-google-client-id",
                "client_secret": "test-google-client-secret",
                "scopes": ["https://www.googleapis.com/auth/tasks"],
            }
        )
    )

    monkeypatch.setattr(
        "app.services.google_tasks.client._run_headless_oauth_flow",
        lambda _settings, *, prompt_for_redirect: credentials,
    )

    result = run_oauth_bootstrap(
        settings=settings,
        headless=True,
        prompt_for_redirect=lambda _prompt: "http://127.0.0.1:1/?code=abc&state=xyz",
    )

    assert result == token_path
    assert json.loads(token_path.read_text(encoding="utf-8"))["refresh_token"] == "refresh-token"


_READONLY_SCOPE = "https://www.googleapis.com/auth/tasks.readonly"


@pytest.fixture(autouse=True)
def _block_token_refresh(monkeypatch) -> None:
    """Fail fast instead of reaching Google's token endpoint."""

    def _refresh(self, _request):
        raise AssertionError("tests must not refresh Google credentials")

    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", _refresh)


def _write_token(path: Path, **overrides) -> None:
    payload = {
        "token": "access-token",
        "refresh_token": "refresh-token",
        "expiry": "2999-01-01T00:00:00Z",
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_load_credentials_keeps_read_access_for_readonly_token(runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    _write_token(settings.token_path(), scopes=[_READONLY_SCOPE])

    credentials = _load_credentials(settings)

    assert credentials.scopes == [_READONLY_SCOPE]


def test_load_credentials_rejects_readonly_token_for_writes(runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    _write_token(settings.token_path(), scopes=[_READONLY_SCOPE])

    with pytest.raises(GoogleTasksApiError, match="Run `uv run google-tasks-auth` again"):
        _load_credentials(settings, require_write=True)


def test_load_credentials_accepts_tasks_scope_for_writes(runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    _write_token(settings.token_path(), scopes=TASKS_SCOPE)

    credentials = _load_credentials(settings, require_write=True)

    assert credentials.scopes == [TASKS_SCOPE]


def test_load_credentials_keeps_reads_for_token_without_scopes(runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    _write_token(settings.token_path())

    credentials = _load_credentials(settings)

    # No scopes are claimed, so a refresh asks only for what was granted.
    assert not credentials.scopes


def test_load_credentials_rejects_token_without_scopes_for_writes(runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    _write_token(settings.token_path())

    with pytest.raises(GoogleTasksApiError, match="Run `uv run google-tasks-auth` again"):
        _load_credentials(settings, require_write=True)


def test_load_credentials_explains_invalid_scope_refresh_failure(
    monkeypatch, runtime_config
) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    _write_token(settings.token_path(), expiry="2000-01-01T00:00:00Z")

    def _refresh(self, _request):
        raise RuntimeError("invalid_scope: Bad Request")

    monkeypatch.setattr("google.oauth2.credentials.Credentials.refresh", _refresh)

    with pytest.raises(GoogleTasksApiError, match="Run `uv run google-tasks-auth` again"):
        _load_credentials(settings)


def test_headless_oauth_flow_requests_tasks_scope(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    requested: dict[str, object] = {}

    class _FakeFlow:
        credentials = object()

        @classmethod
        def from_client_config(cls, _config, *, scopes):
            requested["scopes"] = scopes
            return cls()

        def authorization_url(self, **_kwargs):
            return "https://accounts.example/auth", "state"

        def fetch_token(self, **_kwargs):
            return None

    monkeypatch.setattr(
        "app.services.google_tasks.client._import_google_client_dependencies",
        lambda: (None, None, _FakeFlow, None),
    )

    _run_headless_oauth_flow(
        settings,
        prompt_for_redirect=lambda _prompt: "http://127.0.0.1:1/?code=abc&state=state",
    )

    assert requested["scopes"] == [TASKS_SCOPE]


class _WriteTasksResource:
    """Fake tasks resource with paged listing, insert and delete."""

    def __init__(self, pages=None, delete_error: Exception | None = None, insert_error=None):
        self.pages = pages or [[]]
        self.delete_error = delete_error
        self.insert_error = insert_error
        self.list_calls: list[dict[str, object]] = []
        self.insert_calls: list[dict[str, object]] = []
        self.delete_calls: list[dict[str, object]] = []

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        index = int(kwargs.get("pageToken") or 0)
        payload: dict[str, object] = {"items": self.pages[index]}
        if index + 1 < len(self.pages):
            payload["nextPageToken"] = str(index + 1)
        return _FakeExecute(payload)

    def insert(self, **kwargs):
        self.insert_calls.append(kwargs)
        if self.insert_error:
            raise self.insert_error
        return _FakeExecute({"id": "new-task", "status": "needsAction", **kwargs["body"]})

    def delete(self, **kwargs):
        self.delete_calls.append(kwargs)
        if self.delete_error:
            raise self.delete_error
        return _FakeExecute("")


def _http_error(status: int, message: str, reason: str = "") -> HttpError:
    content = json.dumps(
        {"error": {"code": status, "message": message, "errors": [{"reason": reason}]}}
    ).encode()
    return HttpError(httplib2.Response({"status": status}), content)


def _install_write_service(monkeypatch, tasks_resource, tasklists=None):
    service = _FakeService(_FakeTasklistsResource(tasklists or []), tasks_resource)
    builds: list[dict[str, object]] = []

    def _build(_settings, **kwargs):
        builds.append(kwargs)
        return service

    monkeypatch.setattr("app.services.google_tasks.client._build_tasks_service", _build)
    return service, builds


def test_create_task_inserts_into_default_list_with_due_midnight_utc(
    monkeypatch, runtime_config
) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource()
    service, builds = _install_write_service(monkeypatch, tasks_resource)

    result = create_task(
        settings=settings,
        title="  Renew passport  ",
        notes="Bring the old passport.",
        due="2026-12-24",
    )

    assert result["success"] is True
    assert result["created"] is True
    assert result["task"]["id"] == "new-task"
    assert result["task"]["title"] == "Renew passport"
    assert result["task"]["due"] == "2026-12-24T00:00:00.000Z"
    assert set(result) == {"success", "created", "task"}
    assert tasks_resource.insert_calls == [
        {
            "tasklist": "@default",
            "body": {
                "title": "Renew passport",
                "notes": "Bring the old passport.",
                "due": "2026-12-24T00:00:00.000Z",
            },
        }
    ]
    assert tasks_resource.list_calls[0]["tasklist"] == "@default"
    assert tasks_resource.list_calls[0]["showCompleted"] is False
    assert tasks_resource.list_calls[0]["showAssigned"] is True
    assert builds == [{"require_write": True}]
    assert service.closed is True


def test_create_task_returns_existing_open_task_from_a_later_page(
    monkeypatch, runtime_config
) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource(
        pages=[
            [{"id": f"task-{index}", "title": f"Other {index}", "status": "needsAction"} for index in range(100)],
            [
                {"id": "done", "title": "renew passport", "status": "completed"},
                {"id": "match", "title": " RENEW Passport ", "status": "needsAction"},
            ],
        ]
    )
    service, _builds = _install_write_service(
        monkeypatch, tasks_resource, tasklists=[{"id": "list-1", "title": "Personal"}]
    )

    result = create_task(settings=settings, title="Renew passport", tasklist_title="Personal")

    assert result == {
        "success": True,
        "created": False,
        "task": _normalize_task({"id": "match", "title": " RENEW Passport ", "status": "needsAction"}),
    }
    assert [call.get("pageToken") for call in tasks_resource.list_calls] == [None, "1"]
    assert all(call["tasklist"] == "list-1" for call in tasks_resource.list_calls)
    assert tasks_resource.insert_calls == []
    assert service.closed is True


def test_create_task_ignores_completed_match_and_creates(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource(
        pages=[[{"id": "done", "title": "Renew passport", "status": "completed"}]]
    )
    _install_write_service(monkeypatch, tasks_resource)

    result = create_task(settings=settings, title="Renew passport", tasklist_id="list-1")

    assert result["created"] is True
    assert tasks_resource.insert_calls[0]["tasklist"] == "list-1"
    assert tasks_resource.insert_calls[0]["body"] == {"title": "Renew passport"}


def test_create_task_without_skip_if_exists_does_not_list(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource(
        pages=[[{"id": "match", "title": "Renew passport", "status": "needsAction"}]]
    )
    _install_write_service(monkeypatch, tasks_resource)

    result = create_task(settings=settings, title="Renew passport", skip_if_exists=False)

    assert result["created"] is True
    assert tasks_resource.list_calls == []
    assert len(tasks_resource.insert_calls) == 1


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"title": "  "}, "title is required"),
        ({"title": "Task", "due": "2026-02-30"}, "due must be a YYYY-MM-DD date"),
        ({"title": "Task", "due": "20261224"}, "due must be a YYYY-MM-DD date"),
        ({"title": "Task", "due": "2026-12-24T10:00:00Z"}, "due must be a YYYY-MM-DD date"),
        (
            {"title": "Task", "tasklist_id": "list-1", "tasklist_title": "Personal"},
            "at most one of tasklist_id or tasklist_title",
        ),
    ],
)
def test_create_task_validates_input(runtime_config, kwargs, message) -> None:
    runtime_config()
    settings = get_google_tasks_settings()

    with pytest.raises(ValueError, match=message):
        create_task(settings=settings, **kwargs)


def test_create_task_explains_insufficient_scope_403(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource(
        insert_error=_http_error(
            403, "Request had insufficient authentication scopes.", "insufficientPermissions"
        )
    )
    service, _builds = _install_write_service(monkeypatch, tasks_resource)

    with pytest.raises(GoogleTasksApiError, match="Run `uv run google-tasks-auth` again"):
        create_task(settings=settings, title="Task", skip_if_exists=False)
    assert service.closed is True


def test_create_task_rejects_readonly_token_before_calling_google(
    monkeypatch, runtime_config
) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    _write_token(settings.token_path(), scopes=[_READONLY_SCOPE])

    def _no_build(*_args, **_kwargs):
        raise AssertionError("must not build a Google client")

    monkeypatch.setattr("googleapiclient.discovery.build", _no_build)

    with pytest.raises(GoogleTasksApiError, match="does not grant write access"):
        create_task(settings=settings, title="Task")


def test_delete_task_uses_default_list(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource()
    service, builds = _install_write_service(monkeypatch, tasks_resource)

    result = delete_task(settings=settings, task_id=" task-1 ")

    assert result == {"success": True, "deleted": True}
    assert tasks_resource.delete_calls == [{"tasklist": "@default", "task": "task-1"}]
    assert builds == [{"require_write": True}]
    assert service.closed is True


def test_delete_task_resolves_tasklist_title(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource()
    _install_write_service(
        monkeypatch, tasks_resource, tasklists=[{"id": "list-1", "title": "Personal"}]
    )

    delete_task(settings=settings, task_id="task-1", tasklist_title="Personal")

    assert tasks_resource.delete_calls == [{"tasklist": "list-1", "task": "task-1"}]


@pytest.mark.parametrize("status", [404, 410])
def test_delete_task_treats_missing_task_as_deleted(monkeypatch, runtime_config, status) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource(delete_error=_http_error(status, "Not Found", "notFound"))
    service, _builds = _install_write_service(
        monkeypatch, tasks_resource, tasklists=[{"id": "list-1", "title": "Personal"}]
    )

    result = delete_task(settings=settings, task_id="task-1", tasklist_id="list-1")

    assert result == {"success": True, "deleted": True}
    assert service.closed is True


def test_delete_task_reports_missing_list(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource(delete_error=_http_error(404, "Not Found", "notFound"))
    service, _builds = _install_write_service(monkeypatch, tasks_resource, tasklists=[])

    with pytest.raises(GoogleTasksApiError, match="Task list not found: wrong-list"):
        delete_task(settings=settings, task_id="task-1", tasklist_id="wrong-list")
    assert service.closed is True


def test_delete_task_wraps_other_google_errors(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource(delete_error=_http_error(500, "Backend Error", "backendError"))
    _install_write_service(monkeypatch, tasks_resource)

    with pytest.raises(GoogleTasksApiError, match="Backend Error"):
        delete_task(settings=settings, task_id="task-1")


def test_delete_task_explains_insufficient_scope_403(monkeypatch, runtime_config) -> None:
    runtime_config()
    settings = get_google_tasks_settings()
    tasks_resource = _WriteTasksResource(
        delete_error=_http_error(
            403, "Request had insufficient authentication scopes.", "insufficientPermissions"
        )
    )
    _install_write_service(monkeypatch, tasks_resource)

    with pytest.raises(GoogleTasksApiError, match="Run `uv run google-tasks-auth` again"):
        delete_task(settings=settings, task_id="task-1")


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"task_id": " "}, "task_id is required"),
        (
            {"task_id": "task-1", "tasklist_id": "list-1", "tasklist_title": "Personal"},
            "at most one of tasklist_id or tasklist_title",
        ),
    ],
)
def test_delete_task_validates_input(runtime_config, kwargs, message) -> None:
    runtime_config()
    settings = get_google_tasks_settings()

    with pytest.raises(ValueError, match=message):
        delete_task(settings=settings, **kwargs)
