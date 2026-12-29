"""Google Tasks helpers and OAuth bootstrap."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from datetime import date
from pathlib import Path
import tempfile
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field, ValidationError, model_validator

from shared.settings import GoogleTasksSettings

logger = logging.getLogger(__name__)

TASKS_SCOPE = "https://www.googleapis.com/auth/tasks"
SCOPES = (TASKS_SCOPE,)
REAUTHORIZE_FOR_WRITES_MESSAGE = (
    "Google Tasks token does not grant write access "
    f"({TASKS_SCOPE}). Run `uv run google-tasks-auth` again."
)
TOKEN_URI = "https://oauth2.googleapis.com/token"
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
DEFAULT_TASKLIST_ID = "@default"
DUE_DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")


class GoogleTasksApiError(RuntimeError):
    """Raised when Google Tasks auth or API calls fail."""


class TasklistsFilters(BaseModel):
    """Validated Google task list filters."""

    page_token: str | None = None
    max_results: int = Field(default=100, ge=1, le=100)

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        page_token = payload.get("page_token")
        if isinstance(page_token, str):
            payload["page_token"] = page_token.strip() or None
        return payload


class TasksFilters(BaseModel):
    """Validated Google task filters."""

    tasklist_id: str | None = None
    tasklist_title: str | None = None
    page_token: str | None = None
    max_results: int = Field(default=20, ge=1, le=100)
    show_completed: bool = True
    show_hidden: bool = False
    show_deleted: bool = False
    show_assigned: bool = False

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        for field in ("tasklist_id", "tasklist_title", "page_token"):
            field_value = payload.get(field)
            if isinstance(field_value, str):
                payload[field] = field_value.strip() or None
        return payload

    @model_validator(mode="after")
    def _validate_tasklist_selector(self) -> "TasksFilters":
        if bool(self.tasklist_id) == bool(self.tasklist_title):
            raise ValueError("exactly one of tasklist_id or tasklist_title must be provided")
        return self


class TaskLookup(BaseModel):
    """Validated Google task lookup filters."""

    task_id: str | None = None
    tasklist_id: str | None = None
    tasklist_title: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        for field in ("task_id", "tasklist_id", "tasklist_title"):
            field_value = payload.get(field)
            if isinstance(field_value, str):
                payload[field] = field_value.strip() or None
        return payload

    @model_validator(mode="after")
    def _validate_lookup(self) -> "TaskLookup":
        if not self.task_id:
            raise ValueError("task_id is required")
        if bool(self.tasklist_id) == bool(self.tasklist_title):
            raise ValueError("exactly one of tasklist_id or tasklist_title must be provided")
        return self


def _normalize_write_target(payload: dict[str, Any], fields: tuple[str, ...]) -> None:
    for field in fields:
        field_value = payload.get(field)
        if isinstance(field_value, str):
            payload[field] = field_value.strip() or None


def _validate_optional_tasklist_selector(tasklist_id: str | None, tasklist_title: str | None) -> None:
    if tasklist_id and tasklist_title:
        raise ValueError("at most one of tasklist_id or tasklist_title may be provided")


def _is_calendar_date(value: str) -> bool:
    if not DUE_DATE_PATTERN.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


class TaskCreate(BaseModel):
    """Validated Google task creation input."""

    title: str | None = None
    notes: str | None = None
    due: str | None = None
    tasklist_id: str | None = None
    tasklist_title: str | None = None
    skip_if_exists: bool = True

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        _normalize_write_target(payload, ("title", "notes", "due", "tasklist_id", "tasklist_title"))
        return payload

    @model_validator(mode="after")
    def _validate_create(self) -> "TaskCreate":
        if not self.title:
            raise ValueError("title is required")
        if self.due is not None and not _is_calendar_date(self.due):
            raise ValueError("due must be a YYYY-MM-DD date")
        _validate_optional_tasklist_selector(self.tasklist_id, self.tasklist_title)
        return self

    def due_timestamp(self) -> str | None:
        """Return the due date as RFC 3339 midnight UTC, as Google Tasks expects."""
        return f"{self.due}T00:00:00.000Z" if self.due else None


class TaskDelete(BaseModel):
    """Validated Google task deletion input."""

    task_id: str | None = None
    tasklist_id: str | None = None
    tasklist_title: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        payload = dict(value)
        _normalize_write_target(payload, ("task_id", "tasklist_id", "tasklist_title"))
        return payload

    @model_validator(mode="after")
    def _validate_delete(self) -> "TaskDelete":
        if not self.task_id:
            raise ValueError("task_id is required")
        _validate_optional_tasklist_selector(self.tasklist_id, self.tasklist_title)
        return self


def _import_google_client_dependencies() -> tuple[Any, Any, Any, Any]:
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ModuleNotFoundError as exc:
        raise GoogleTasksApiError(
            "Google Tasks dependencies are not installed. Run `uv sync --group dev`."
        ) from exc
    return Request, Credentials, InstalledAppFlow, build


def _read_token_info(settings: GoogleTasksSettings) -> dict[str, Any]:
    token_path = settings.token_path()
    if not token_path.is_file():
        raise GoogleTasksApiError(f"Google Tasks token file not found: {token_path}")

    try:
        payload = json.loads(token_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise GoogleTasksApiError(
            f"Google Tasks token file is not valid JSON: {token_path}"
        ) from exc

    if not isinstance(payload, dict):
        raise GoogleTasksApiError(f"Google Tasks token file must contain a JSON object: {token_path}")
    return payload


def _write_token_file(token_path: Path, token_json: str) -> None:
    """Replace the token file, readable by its owner only.

    A refresh running as root keeps the file's owner, so that the user who owns
    the file can still read it.
    """
    token_path.parent.mkdir(parents=True, exist_ok=True)
    previous = token_path.stat() if token_path.exists() else None
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=token_path.parent,
        prefix=f"{token_path.name}.",
        suffix=".tmp",
        delete=False,
    ) as tmp_file:
        tmp_file.write(token_json)
        tmp_path = Path(tmp_file.name)
    tmp_path.chmod(0o600)
    if previous is not None and os.geteuid() == 0:
        os.chown(tmp_path, previous.st_uid, previous.st_gid)
    os.replace(tmp_path, token_path)


def _token_scopes(token_info: Mapping[str, Any]) -> list[str] | None:
    scopes = token_info.get("scopes")
    if isinstance(scopes, str):
        scopes = scopes.split()
    if not isinstance(scopes, list) or not scopes:
        return None
    return [scope for scope in scopes if isinstance(scope, str)]


def _load_credentials(settings: GoogleTasksSettings, *, require_write: bool = False) -> Any:
    Request, Credentials, _InstalledAppFlow, _build = _import_google_client_dependencies()
    token_info = _read_token_info(settings)
    token_info["client_id"] = settings.google_tasks_client_id
    token_info["client_secret"] = settings.google_tasks_client_secret
    token_info.setdefault("token_uri", TOKEN_URI)

    # Load with the scopes the token was minted for, so a refresh never asks
    # for more than it holds and a read-only token can still serve reads. A
    # token that doesn't record its scopes keeps serving reads, but writes
    # need a token known to hold the tasks scope.
    scopes = _token_scopes(token_info)
    if require_write and (scopes is None or TASKS_SCOPE not in scopes):
        raise GoogleTasksApiError(REAUTHORIZE_FOR_WRITES_MESSAGE)

    try:
        credentials = Credentials.from_authorized_user_info(token_info, scopes=scopes)
    except ValueError as exc:
        raise GoogleTasksApiError(
            f"Failed to load authorized user credentials from {settings.token_path()}"
        ) from exc

    if not credentials.valid:
        if not credentials.refresh_token:
            raise GoogleTasksApiError(
                "Google Tasks credentials are invalid and do not include a refresh token. "
                "Run `uv run google-tasks-auth` again."
            )
        try:
            credentials.refresh(Request())
        except Exception as exc:  # pragma: no cover - exercised via wrapper tests
            if "invalid_scope" in str(exc):
                raise GoogleTasksApiError(REAUTHORIZE_FOR_WRITES_MESSAGE) from exc
            raise GoogleTasksApiError(f"Failed to refresh Google Tasks credentials: {exc}") from exc
        _write_token_file(settings.token_path(), credentials.to_json())

    return credentials


def _build_tasks_service(settings: GoogleTasksSettings, *, require_write: bool = False) -> Any:
    _Request, _Credentials, _InstalledAppFlow, build = _import_google_client_dependencies()
    credentials = _load_credentials(settings, require_write=require_write)
    try:
        return build("tasks", "v1", credentials=credentials, cache_discovery=False)
    except Exception as exc:
        raise GoogleTasksApiError(f"Failed to build Google Tasks client: {exc}") from exc


def _run_local_oauth_flow(settings: GoogleTasksSettings) -> Any:
    _Request, _Credentials, InstalledAppFlow, _build = _import_google_client_dependencies()
    client_config = {
        "installed": {
            "client_id": settings.google_tasks_client_id,
            "client_secret": settings.google_tasks_client_secret,
            "auth_uri": AUTH_URI,
            "token_uri": TOKEN_URI,
        }
    }
    try:
        flow = InstalledAppFlow.from_client_config(client_config, scopes=list(SCOPES))
        return flow.run_local_server(port=0, open_browser=True, access_type="offline", prompt="consent")
    except Exception as exc:
        raise GoogleTasksApiError(f"Failed to authorize Google Tasks: {exc}") from exc


def _run_headless_oauth_flow(
    settings: GoogleTasksSettings,
    *,
    prompt_for_redirect: Any = input,
) -> Any:
    _Request, _Credentials, InstalledAppFlow, _build = _import_google_client_dependencies()
    client_config = {
        "installed": {
            "client_id": settings.google_tasks_client_id,
            "client_secret": settings.google_tasks_client_secret,
            "auth_uri": AUTH_URI,
            "token_uri": TOKEN_URI,
        }
    }
    try:
        flow = InstalledAppFlow.from_client_config(client_config, scopes=list(SCOPES))
        flow.redirect_uri = "http://127.0.0.1:1/"
        auth_url, _state = flow.authorization_url(access_type="offline", prompt="consent")
        print("Open this URL in a browser and complete Google sign-in:")
        print(auth_url)
        redirect_url = prompt_for_redirect(
            "Paste the full redirect URL from the browser address bar: "
        ).strip()
        parsed = urlparse(redirect_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise GoogleTasksApiError("Pasted redirect URL is not valid")
        authorization_response = redirect_url.replace("http://", "https://", 1)
        flow.fetch_token(authorization_response=authorization_response)
        return flow.credentials
    except GoogleTasksApiError:
        raise
    except Exception as exc:
        raise GoogleTasksApiError(f"Failed to authorize Google Tasks: {exc}") from exc


def _close_service(service: Any) -> None:
    close = getattr(service, "close", None)
    if callable(close):
        close()


def _normalize_tasklist(tasklist: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": tasklist.get("id"),
        "title": tasklist.get("title"),
        "updated": tasklist.get("updated"),
        "self_link": tasklist.get("selfLink"),
    }


def _normalize_task(task: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": task.get("id"),
        "title": task.get("title"),
        "status": task.get("status"),
        "notes": task.get("notes"),
        "due": task.get("due"),
        "completed": task.get("completed"),
        "updated": task.get("updated"),
        "deleted": task.get("deleted"),
        "hidden": task.get("hidden"),
        "parent": task.get("parent"),
        "position": task.get("position"),
        "web_view_link": task.get("webViewLink"),
        "self_link": task.get("selfLink"),
        "links": task.get("links") or [],
        "assignment_info": task.get("assignmentInfo"),
    }


def _resolve_tasklist_id(
    service: Any,
    *,
    tasklist_id: str | None,
    tasklist_title: str | None,
) -> tuple[str, str | None]:
    if tasklist_id:
        return tasklist_id, tasklist_title

    payload = service.tasklists().list(maxResults=100).execute()
    items = payload.get("items")
    if not isinstance(items, list):
        items = []
    matches = [
        item
        for item in items
        if isinstance(item, Mapping) and item.get("title") == tasklist_title
    ]
    if not matches:
        raise GoogleTasksApiError(f"Task list not found: {tasklist_title}")
    if len(matches) > 1:
        raise GoogleTasksApiError(f"Multiple task lists matched: {tasklist_title}")
    resolved_tasklist_id = matches[0].get("id")
    if not isinstance(resolved_tasklist_id, str) or not resolved_tasklist_id:
        raise GoogleTasksApiError(f"Task list ID missing for: {tasklist_title}")
    resolved_title = matches[0].get("title")
    return resolved_tasklist_id, resolved_title if isinstance(resolved_title, str) else tasklist_title


def run_oauth_bootstrap(
    *,
    settings: GoogleTasksSettings,
    headless: bool = False,
    prompt_for_redirect: Any = input,
) -> Path:
    """Run the installed-app OAuth flow and persist token state."""
    credentials = (
        _run_headless_oauth_flow(settings, prompt_for_redirect=prompt_for_redirect)
        if headless
        else _run_local_oauth_flow(settings)
    )
    token_path = settings.token_path()
    _write_token_file(token_path, credentials.to_json())
    return token_path


def list_tasklists(
    *,
    settings: GoogleTasksSettings,
    page_token: str | None = None,
    max_results: int = 100,
) -> dict[str, Any]:
    """List Google task lists for the configured personal account."""
    try:
        filters = TasklistsFilters.model_validate(
            {"page_token": page_token, "max_results": max_results}
        )
    except ValidationError as exc:
        message = exc.errors()[0]["msg"] if exc.errors() else "invalid task list filters"
        raise ValueError(message) from exc

    try:
        service = _build_tasks_service(settings)
        params: dict[str, Any] = {"maxResults": filters.max_results}
        if filters.page_token:
            params["pageToken"] = filters.page_token
        payload = service.tasklists().list(**params).execute()
    except GoogleTasksApiError:
        raise
    except Exception as exc:
        raise GoogleTasksApiError(str(exc)) from exc
    finally:
        if "service" in locals():
            _close_service(service)

    items = payload.get("items")
    tasklists = [_normalize_tasklist(item) for item in items or [] if isinstance(item, Mapping)]
    return {
        "success": True,
        "count": len(tasklists),
        "filters": filters.model_dump(),
        "next_page_token": payload.get("nextPageToken"),
        "tasklists": tasklists,
    }


def list_tasks(
    *,
    settings: GoogleTasksSettings,
    tasklist_id: str | None = None,
    tasklist_title: str | None = None,
    page_token: str | None = None,
    max_results: int = 20,
    show_completed: bool = True,
    show_hidden: bool = False,
    show_deleted: bool = False,
    show_assigned: bool = False,
) -> dict[str, Any]:
    """List Google tasks from a selected task list."""
    try:
        filters = TasksFilters.model_validate(
            {
                "tasklist_id": tasklist_id,
                "tasklist_title": tasklist_title,
                "page_token": page_token,
                "max_results": max_results,
                "show_completed": show_completed,
                "show_hidden": show_hidden,
                "show_deleted": show_deleted,
                "show_assigned": show_assigned,
            }
        )
    except ValidationError as exc:
        message = exc.errors()[0]["msg"] if exc.errors() else "invalid task filters"
        raise ValueError(message) from exc

    try:
        service = _build_tasks_service(settings)
        resolved_tasklist_id, resolved_tasklist_title = _resolve_tasklist_id(
            service,
            tasklist_id=filters.tasklist_id,
            tasklist_title=filters.tasklist_title,
        )
        params: dict[str, Any] = {
            "tasklist": resolved_tasklist_id,
            "maxResults": filters.max_results,
            "showCompleted": filters.show_completed,
            "showHidden": filters.show_hidden,
            "showDeleted": filters.show_deleted,
            "showAssigned": filters.show_assigned,
        }
        if filters.page_token:
            params["pageToken"] = filters.page_token
        payload = service.tasks().list(**params).execute()
    except GoogleTasksApiError:
        raise
    except Exception as exc:
        raise GoogleTasksApiError(str(exc)) from exc
    finally:
        if "service" in locals():
            _close_service(service)

    items = payload.get("items")
    tasks = [_normalize_task(item) for item in items or [] if isinstance(item, Mapping)]
    return {
        "success": True,
        "count": len(tasks),
        "filters": {
            "tasklist_id": resolved_tasklist_id,
            "tasklist_title": resolved_tasklist_title,
            "page_token": filters.page_token,
            "max_results": filters.max_results,
            "show_completed": filters.show_completed,
            "show_hidden": filters.show_hidden,
            "show_deleted": filters.show_deleted,
            "show_assigned": filters.show_assigned,
        },
        "next_page_token": payload.get("nextPageToken"),
        "tasks": tasks,
    }


def get_task(
    *,
    settings: GoogleTasksSettings,
    task_id: str,
    tasklist_id: str | None = None,
    tasklist_title: str | None = None,
) -> dict[str, Any]:
    """Fetch a single Google task by ID."""
    try:
        lookup = TaskLookup.model_validate(
            {
                "task_id": task_id,
                "tasklist_id": tasklist_id,
                "tasklist_title": tasklist_title,
            }
        )
    except ValidationError as exc:
        message = exc.errors()[0]["msg"] if exc.errors() else "invalid task lookup"
        raise ValueError(message) from exc

    try:
        service = _build_tasks_service(settings)
        resolved_tasklist_id, _resolved_tasklist_title = _resolve_tasklist_id(
            service,
            tasklist_id=lookup.tasklist_id,
            tasklist_title=lookup.tasklist_title,
        )
        payload = service.tasks().get(tasklist=resolved_tasklist_id, task=lookup.task_id).execute()
    except GoogleTasksApiError:
        raise
    except Exception as exc:
        raise GoogleTasksApiError(str(exc)) from exc
    finally:
        if "service" in locals():
            _close_service(service)

    if not isinstance(payload, Mapping):
        raise GoogleTasksApiError("Google Tasks API response did not include a task object")
    return {
        "success": True,
        "task": _normalize_task(payload),
    }


def _http_status(exc: Exception) -> int | None:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "resp", None), "status", None)
    try:
        return int(status) if status is not None else None
    except (TypeError, ValueError):
        return None


def _is_insufficient_scope_error(exc: Exception) -> bool:
    if _http_status(exc) != 403:
        return False
    content = getattr(exc, "content", b"")
    if isinstance(content, bytes):
        content = content.decode("utf-8", errors="replace")
    text = f"{exc} {content}".lower()
    return "insufficient" in text and ("scope" in text or "permission" in text)


def _title_key(title: object) -> str | None:
    return title.strip().casefold() if isinstance(title, str) else None


def _find_open_task_by_title(service: Any, *, tasklist_id: str, title: str) -> Mapping[str, Any] | None:
    wanted = _title_key(title)
    page_token: str | None = None
    while True:
        params: dict[str, Any] = {
            "tasklist": tasklist_id,
            "maxResults": 100,
            "showCompleted": False,
            "showHidden": False,
            "showDeleted": False,
            "showAssigned": True,
        }
        if page_token:
            params["pageToken"] = page_token
        payload = service.tasks().list(**params).execute()
        for item in payload.get("items") or []:
            if (
                isinstance(item, Mapping)
                and item.get("status") == "needsAction"
                and not item.get("deleted")
                and _title_key(item.get("title")) == wanted
            ):
                return item
        next_page_token = payload.get("nextPageToken")
        if not next_page_token or next_page_token == page_token:
            return None
        page_token = next_page_token


def create_task(
    *,
    settings: GoogleTasksSettings,
    title: str,
    notes: str | None = None,
    due: str | None = None,
    tasklist_id: str | None = None,
    tasklist_title: str | None = None,
    skip_if_exists: bool = True,
) -> dict[str, Any]:
    """Create a Google task, or return a matching open task when asked to."""
    try:
        request = TaskCreate.model_validate(
            {
                "title": title,
                "notes": notes,
                "due": due,
                "tasklist_id": tasklist_id,
                "tasklist_title": tasklist_title,
                "skip_if_exists": skip_if_exists,
            }
        )
    except ValidationError as exc:
        message = exc.errors()[0]["msg"] if exc.errors() else "invalid task"
        raise ValueError(message) from exc

    created = False
    try:
        service = _build_tasks_service(settings, require_write=True)
        resolved_tasklist_id, _resolved_tasklist_title = _resolve_tasklist_id(
            service,
            tasklist_id=request.tasklist_id or (None if request.tasklist_title else DEFAULT_TASKLIST_ID),
            tasklist_title=request.tasklist_title,
        )
        payload = (
            _find_open_task_by_title(service, tasklist_id=resolved_tasklist_id, title=request.title)
            if request.skip_if_exists
            else None
        )
        if payload is None:
            body: dict[str, Any] = {"title": request.title}
            if request.notes:
                body["notes"] = request.notes
            if request.due:
                body["due"] = request.due_timestamp()
            payload = service.tasks().insert(tasklist=resolved_tasklist_id, body=body).execute()
            created = True
    except GoogleTasksApiError:
        raise
    except Exception as exc:
        if _is_insufficient_scope_error(exc):
            raise GoogleTasksApiError(REAUTHORIZE_FOR_WRITES_MESSAGE) from exc
        raise GoogleTasksApiError(str(exc)) from exc
    finally:
        if "service" in locals():
            _close_service(service)

    if not isinstance(payload, Mapping):
        raise GoogleTasksApiError("Google Tasks API response did not include a task object")
    return {
        "success": True,
        "created": created,
        "task": _normalize_task(payload),
    }


def _ensure_tasklist_exists(service: Any, tasklist_id: str) -> None:
    """Raise when a task list is missing.

    Google answers 404 for a wrong list as well as for a deleted task, so a
    404 on delete counts as already deleted only when the list exists.
    """
    if tasklist_id == DEFAULT_TASKLIST_ID:
        return
    try:
        service.tasklists().get(tasklist=tasklist_id).execute()
    except Exception as exc:
        if _http_status(exc) in {404, 410}:
            raise GoogleTasksApiError(f"Task list not found: {tasklist_id}") from exc
        raise


def delete_task(
    *,
    settings: GoogleTasksSettings,
    task_id: str,
    tasklist_id: str | None = None,
    tasklist_title: str | None = None,
) -> dict[str, Any]:
    """Delete a Google task. A task that is already gone counts as deleted."""
    try:
        request = TaskDelete.model_validate(
            {
                "task_id": task_id,
                "tasklist_id": tasklist_id,
                "tasklist_title": tasklist_title,
            }
        )
    except ValidationError as exc:
        message = exc.errors()[0]["msg"] if exc.errors() else "invalid task deletion"
        raise ValueError(message) from exc

    try:
        service = _build_tasks_service(settings, require_write=True)
        resolved_tasklist_id, _resolved_tasklist_title = _resolve_tasklist_id(
            service,
            tasklist_id=request.tasklist_id or (None if request.tasklist_title else DEFAULT_TASKLIST_ID),
            tasklist_title=request.tasklist_title,
        )
        try:
            service.tasks().delete(tasklist=resolved_tasklist_id, task=request.task_id).execute()
        except Exception as exc:
            if _is_insufficient_scope_error(exc) or _http_status(exc) not in {404, 410}:
                raise
            _ensure_tasklist_exists(service, resolved_tasklist_id)
    except GoogleTasksApiError:
        raise
    except Exception as exc:
        if _is_insufficient_scope_error(exc):
            raise GoogleTasksApiError(REAUTHORIZE_FOR_WRITES_MESSAGE) from exc
        raise GoogleTasksApiError(str(exc)) from exc
    finally:
        if "service" in locals():
            _close_service(service)

    return {"success": True, "deleted": True}
