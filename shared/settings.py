"""Typed runtime settings for API, MCP, and scripts."""

import importlib
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, model_validator

# Ownership and runtime key groups
ENV_OWNED_KEYS = frozenset(
    {
        "ADMIN_TOKEN",
        "WHEREABOUTS_TOKEN",
        "WATCH_RECORDINGS_TOKEN",
        "WATCH_RECORDINGS_DIR",
        "MCP_PUBLIC_BASE_URL",
        "MCP_GITHUB_CLIENT_ID",
        "MCP_GITHUB_CLIENT_SECRET",
        "MCP_GITHUB_ALLOWED_USER_ID",
        "MCP_OAUTH_JWT_SIGNING_KEY",
        "MCP_STATIC_BEARER_TOKEN",
        "CLOUDFLARE_API_TOKEN",
        "GOOGLE_TASKS_CLIENT_ID",
        "GOOGLE_TASKS_CLIENT_SECRET",
        "GOOGLE_TASKS_TOKEN_PATH",
        "NOTION_API_KEY",
        "NOTION_LINKS_DATABASE_URL",
        "NOTION_WORK_ITEMS_DATABASE_URL",
        "NOTION_GREENHOUSE_EXPERIMENTS_DATABASE_URL",
        "SMTP_EMAIL",
        "SMTP_APP_PASSWORD",
        "SMTP_HOST",
        "SMTP_PORT",
        "AWS_ACCESS_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "VIDWIZ_DB_URL",
        "TRACKCROW_DB_URL",
        "SMASHDIARY_DB_URL",
        "TRACKCROW_MCP_USER_UUID",
        "RESTORE_PG_PASSWORD",
    }
)

SMTP_ENV_KEYS = frozenset({"SMTP_EMAIL", "SMTP_APP_PASSWORD", "SMTP_HOST", "SMTP_PORT"})

COMMON_CONFIG_KEYS = frozenset(
    {
        "LOG_LEVEL",
        "LOG_FORMAT",
        "LOG_DATE_FORMAT",
        "LOG_FILE",
        "EMAIL_ENABLED",
        "NOTIFICATION_EMAIL_RECIPIENT",
        "WHATSAPP_ENABLED",
        "WHATSAPP_SOCKET_PATH",
        "WHATSAPP_TARGET_FAMILY",
        "WHATSAPP_TARGET_PERSONAL",
        "WHATSAPP_TIMEOUT_SECONDS",
    }
)

API_CONFIG_KEYS = frozenset(
    {
        "APP_NAME",
        "LOCATION_DB_PATH",
        "GEOFENCE_MAPPING_PATH",
        "PRIVATE_PLACES_PATH",
        "PLACE_NAMES_PATH",
        "GEOFENCE_SUBJECT_TEMPLATE",
        "GEOFENCE_WHATSAPP_ENABLED",
        "GEOFENCE_EMAIL_TEMPLATE",
        "GEOFENCE_WHATSAPP_ENTERED_TEMPLATE",
        "GEOFENCE_WHATSAPP_EXITED_TEMPLATE",
        "GEOFENCE_UPDATES_RECIPIENT",
        "GEOFENCE_SENDER_NAME",
        "HEALTH_CACHE_TTL_SECONDS",
    }
)

BACKUP_ARTIFACT_CONFIG_KEYS = frozenset(
    {
        "BACKUP_BUCKET",
        "VIDWIZ_S3_PREFIX",
        "TRACKCROW_S3_PREFIX",
        "SMASHDIARY_S3_PREFIX",
        "VIDWIZ_DUMP_FILENAME",
        "TRACKCROW_DUMP_FILENAME",
        "SMASHDIARY_DUMP_FILENAME",
    }
)

BACKUP_DB_CONFIG_KEYS = frozenset({"DB_DUMP_DIR"})

BACKUP_GDRIVE_CONFIG_KEYS = frozenset(
    {
        "GDRIVE_SOURCE",
        "GDRIVE_DESTINATION",
        "GDRIVE_FOLDERS",
    }
)

RESTORE_DB_TEST_CONFIG_KEYS = frozenset(
    {
        "RESTORE_PG_IMAGE",
        "RESTORE_TIMEOUT_SECONDS",
        "RESTORE_TEMP_DIR",
        "VIDWIZ_RESTORE_TEST_QUERY",
        "VIDWIZ_RESTORE_EXPECTED_OUTPUT",
        "TRACKCROW_RESTORE_TEST_QUERY",
        "TRACKCROW_RESTORE_EXPECTED_OUTPUT",
        "SMASHDIARY_RESTORE_TEST_QUERY",
        "SMASHDIARY_RESTORE_EXPECTED_OUTPUT",
    }
)

SHIKARI_CONFIG_KEYS = frozenset(
    {
        "SHIKARI_DB_PATH",
        "SHIKARI_SESSIONS_PATH",
        "SHIKARI_OUTPUTS_PATH",
        "SHIKARI_DEFAULT_THEME",
        "SHIKARI_DEFAULT_OUTPUT_FORMAT",
    }
)

CONFIG_OWNED_KEYS = (
    COMMON_CONFIG_KEYS
    | API_CONFIG_KEYS
    | BACKUP_ARTIFACT_CONFIG_KEYS
    | BACKUP_DB_CONFIG_KEYS
    | BACKUP_GDRIVE_CONFIG_KEYS
    | SHIKARI_CONFIG_KEYS
    | RESTORE_DB_TEST_CONFIG_KEYS
)

API_RUNTIME_CONFIG_KEYS = COMMON_CONFIG_KEYS | API_CONFIG_KEYS
MCP_RUNTIME_CONFIG_KEYS = COMMON_CONFIG_KEYS
BACKUP_DB_RUNTIME_CONFIG_KEYS = (
    COMMON_CONFIG_KEYS | BACKUP_ARTIFACT_CONFIG_KEYS | BACKUP_DB_CONFIG_KEYS
)
RESTORE_DB_TEST_RUNTIME_CONFIG_KEYS = (
    COMMON_CONFIG_KEYS | BACKUP_ARTIFACT_CONFIG_KEYS | RESTORE_DB_TEST_CONFIG_KEYS
)
BACKUP_GDRIVE_RUNTIME_CONFIG_KEYS = COMMON_CONFIG_KEYS | BACKUP_GDRIVE_CONFIG_KEYS
SHIKARI_RUNTIME_CONFIG_KEYS = COMMON_CONFIG_KEYS | SHIKARI_CONFIG_KEYS

ALL_SETTINGS_KEYS = ENV_OWNED_KEYS | CONFIG_OWNED_KEYS
CONFIG_MODULE_PATH = "app.config.config"
PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = PROJECT_ROOT / ".env"


# Source loading and ownership audit
def _import_repo_config() -> Mapping[str, Any]:
    try:
        module = importlib.import_module(CONFIG_MODULE_PATH)
    except ModuleNotFoundError as exc:
        if exc.name == CONFIG_MODULE_PATH:
            raise ValueError(
                "Missing app/config/config.py. Create it from app/config/config.example.py"
            ) from exc
        raise

    config = getattr(module, "CONFIG", None)
    if not isinstance(config, Mapping):
        raise ValueError("app/config/config.py must define CONFIG as a dictionary")
    return config


def _validate_repo_config_ownership(config: Mapping[str, Any]) -> None:
    wrong_keys = sorted(key for key in config if key in ENV_OWNED_KEYS)
    if wrong_keys:
        raise ValueError(
            f"app/config/config.py contains env-owned keys: {', '.join(wrong_keys)}"
        )


def _validate_repo_config_required_keys(
    config: Mapping[str, Any],
    required_keys: frozenset[str] = API_RUNTIME_CONFIG_KEYS,
) -> None:
    missing_keys = sorted(key for key in required_keys if key not in config)
    if missing_keys:
        raise ValueError(
            f"app/config/config.py is missing required keys: {', '.join(missing_keys)}"
        )


def _load_repo_config_values(
    required_keys: frozenset[str] = API_RUNTIME_CONFIG_KEYS,
) -> dict[str, Any]:
    config = _import_repo_config()
    _validate_repo_config_ownership(config)
    _validate_repo_config_required_keys(config, required_keys=required_keys)
    return {key: config[key] for key in required_keys}


def _collect_env_values() -> dict[str, str]:
    values: dict[str, str] = {}

    for key, value in dotenv_values(ENV_FILE).items():
        if key in ALL_SETTINGS_KEYS and isinstance(value, str) and value.strip():
            values[key] = value

    for key in ALL_SETTINGS_KEYS:
        value = os.environ.get(key)
        if value is not None and value.strip():
            values[key] = value

    return values


def _validate_env_ownership(values: Mapping[str, str]) -> None:
    wrong_keys = sorted(key for key in values if key in CONFIG_OWNED_KEYS)
    if wrong_keys:
        raise ValueError(
            ".env/environment contains app/config/config.py-owned keys: "
            f"{', '.join(wrong_keys)}"
        )


def _load_env_values() -> dict[str, str]:
    values = _collect_env_values()
    _validate_env_ownership(values)
    return {key: value for key, value in values.items() if key in ENV_OWNED_KEYS}


def _build_payload(
    config_keys: frozenset[str] = API_RUNTIME_CONFIG_KEYS,
) -> dict[str, Any]:
    payload = {
        **_load_repo_config_values(required_keys=config_keys),
        **_load_env_values(),
    }
    return {key.lower(): value for key, value in payload.items()}


# Base settings models
class LoggingSettings(BaseModel):
    """Logging configuration shared by app and scripts."""

    level: str
    format: str
    date_format: str
    file: str


class SmtpSettings(BaseModel):
    """SMTP configuration for email notifications."""

    email: str
    app_password: str
    host: str
    port: int


class WhatsAppSettings(BaseModel):
    """WhatsApp sender configuration."""

    socket_path: str = Field(min_length=1)
    target: str
    timeout_seconds: int = Field(gt=5)


class NotificationSettings(BaseModel):
    """Personal WhatsApp target, and the mailbox to use when WhatsApp fails."""

    whatsapp: WhatsAppSettings
    smtp: SmtpSettings | None = None
    email_recipient: str | None = None


class RuntimeSettings(BaseModel):
    """Base settings with shared logging configuration."""

    # Validation errors are logged, and would otherwise quote secret values.
    model_config = ConfigDict(hide_input_in_errors=True)

    log_level: str
    log_format: str
    log_date_format: str
    log_file: str
    email_enabled: bool
    whatsapp_enabled: bool
    whatsapp_socket_path: str | None = None
    whatsapp_target_family: str | None = None
    whatsapp_target_personal: str | None = None
    whatsapp_timeout_seconds: int
    notification_email_recipient: str | None = None
    smtp_email: str | None = None
    smtp_app_password: str | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None

    def logging_settings(self) -> LoggingSettings:
        return LoggingSettings(
            level=self.log_level,
            format=self.log_format,
            date_format=self.log_date_format,
            file=self.log_file,
        )

    def _validate_whatsapp_transport(self) -> None:
        if self.whatsapp_enabled:
            if not self.whatsapp_socket_path or not self.whatsapp_socket_path.strip():
                raise ValueError("WHATSAPP_SOCKET_PATH is required when WHATSAPP_ENABLED is true")
            if self.whatsapp_timeout_seconds <= 5:
                raise ValueError("WHATSAPP_TIMEOUT_SECONDS must exceed 5 seconds")
            for target in (self.whatsapp_target_family, self.whatsapp_target_personal):
                if target and target.startswith("whatsapp:"):
                    raise ValueError("WhatsApp targets must not contain the legacy whatsapp: prefix")

    def _validate_smtp(self) -> None:
        if not self.smtp_email:
            raise ValueError("SMTP_EMAIL is required when EMAIL_ENABLED is true")
        if not self.smtp_app_password:
            raise ValueError("SMTP_APP_PASSWORD is required when EMAIL_ENABLED is true")
        if not self.smtp_host:
            raise ValueError("SMTP_HOST is required when EMAIL_ENABLED is true")
        if self.smtp_port is None:
            raise ValueError("SMTP_PORT is required when EMAIL_ENABLED is true")

    def _validate_personal_notifications(self) -> None:
        self._validate_whatsapp_transport()
        if not self.whatsapp_enabled:
            return
        if not self.whatsapp_target_personal:
            raise ValueError("WHATSAPP_TARGET_PERSONAL is required when WHATSAPP_ENABLED is true")
        if self.email_enabled:
            if not self.notification_email_recipient:
                raise ValueError(
                    "NOTIFICATION_EMAIL_RECIPIENT is required when "
                    "WHATSAPP_ENABLED and EMAIL_ENABLED are true"
                )
            self._validate_smtp()

    def smtp_settings(self) -> SmtpSettings:
        if (
            not self.smtp_email
            or not self.smtp_app_password
            or not self.smtp_host
            or self.smtp_port is None
        ):
            raise ValueError("SMTP settings are not configured")
        return SmtpSettings(
            email=self.smtp_email,
            app_password=self.smtp_app_password,
            host=self.smtp_host,
            port=self.smtp_port,
        )

    def _build_whatsapp_settings(self, target: str | None) -> WhatsAppSettings:
        if not self.whatsapp_socket_path or not target:
            raise ValueError("WhatsApp settings are not configured")
        return WhatsAppSettings(
            socket_path=self.whatsapp_socket_path,
            target=target,
            timeout_seconds=self.whatsapp_timeout_seconds,
        )

    def whatsapp_settings_for_geofence(self) -> WhatsAppSettings:
        return self._build_whatsapp_settings(self.whatsapp_target_family)

    def notification_settings(self) -> NotificationSettings:
        """Personal messages: WhatsApp first, then email when EMAIL_ENABLED is true."""
        return NotificationSettings(
            whatsapp=self._build_whatsapp_settings(self.whatsapp_target_personal),
            smtp=self.smtp_settings() if self.email_enabled else None,
            email_recipient=self.notification_email_recipient,
        )


# Runtime settings models
class ScriptNotificationSettings(RuntimeSettings):
    """Runtime settings for scripts with optional WhatsApp notifications."""

    @model_validator(mode="after")
    def _validate_script_whatsapp_config(self) -> "ScriptNotificationSettings":
        self._validate_personal_notifications()
        return self


class ApiSettings(RuntimeSettings):
    """Settings required by the FastAPI runtime."""

    app_name: str
    location_db_path: str
    geofence_mapping_path: str
    private_places_path: str
    place_names_path: str
    admin_token: str
    whereabouts_token: str = Field(min_length=32)
    watch_recordings_token: str | None = Field(default=None, min_length=32, repr=False)
    watch_recordings_dir: Path | None = None
    health_cache_ttl_seconds: int = Field(gt=0)
    geofence_subject_template: str
    geofence_whatsapp_enabled: bool
    geofence_email_template: str
    geofence_whatsapp_entered_template: str
    geofence_whatsapp_exited_template: str
    geofence_updates_recipient: str
    geofence_sender_name: str | None

    @model_validator(mode="after")
    def _validate_watch_upload(self) -> "ApiSettings":
        token, directory = self.watch_recordings_token, self.watch_recordings_dir
        if (token is None) != (directory is None):
            raise ValueError("Set WATCH_RECORDINGS_TOKEN and WATCH_RECORDINGS_DIR together")
        if token is not None:
            if not re.fullmatch(r"[!-~]+", token) or token in (self.admin_token, self.whereabouts_token):
                raise ValueError("WATCH_RECORDINGS_TOKEN must be a separate printable bearer token")
        if directory is not None and not directory.is_absolute():
            raise ValueError("WATCH_RECORDINGS_DIR must be an absolute path")
        return self

    @model_validator(mode="after")
    def _validate_api_notification_channels(self) -> "ApiSettings":
        if not (self.email_enabled or (self.whatsapp_enabled and self.geofence_whatsapp_enabled)):
            raise ValueError(
                "At least one geofence notification channel must be enabled: "
                "EMAIL_ENABLED or WHATSAPP_ENABLED"
            )
        if self.email_enabled:
            self._validate_smtp()
        self._validate_whatsapp_transport()
        if self.whatsapp_enabled and self.geofence_whatsapp_enabled and not self.whatsapp_target_family:
            raise ValueError("WHATSAPP_TARGET_FAMILY is required when WHATSAPP_ENABLED is true")
        return self


class McpSettings(RuntimeSettings):
    """Settings required by the MCP runtime."""

    mcp_public_base_url: str
    mcp_github_client_id: str
    mcp_github_client_secret: str
    mcp_github_allowed_user_id: int = Field(gt=0)
    mcp_oauth_jwt_signing_key: str
    mcp_static_bearer_token: str
    trackcrow_db_url: str
    trackcrow_mcp_user_uuid: str

    @model_validator(mode="after")
    def _validate_mcp_config(self) -> "McpSettings":
        self._validate_personal_notifications()
        if not self.trackcrow_db_url:
            raise ValueError("TRACKCROW_DB_URL is required for the MCP server")
        if not self.trackcrow_mcp_user_uuid:
            raise ValueError("TRACKCROW_MCP_USER_UUID is required for the MCP server")
        return self


class CloudflareSettings(RuntimeSettings):
    """Settings required by Cloudflare scripts and MCP tools."""

    cloudflare_api_token: str


class GoogleTasksSettings(RuntimeSettings):
    """Settings required by Google Tasks scripts and MCP tools."""

    google_tasks_client_id: str
    google_tasks_client_secret: str
    google_tasks_token_path: str

    def token_path(self) -> Path:
        return Path(self.google_tasks_token_path)


class NotionSettings(RuntimeSettings):
    """Settings required by Notion MCP tools."""

    notion_api_key: str
    notion_links_database_url: str
    notion_work_items_database_url: str
    notion_greenhouse_experiments_database_url: str


class BackupArtifactSettings(ScriptNotificationSettings):
    """Shared settings for DB backup artifacts stored in S3."""

    aws_access_key: str
    aws_secret_access_key: str
    backup_bucket: str
    vidwiz_s3_prefix: str
    trackcrow_s3_prefix: str
    smashdiary_s3_prefix: str
    vidwiz_dump_filename: str
    trackcrow_dump_filename: str
    smashdiary_dump_filename: str


class BackupDbSettings(BackupArtifactSettings):
    """Settings required by the database backup script."""

    vidwiz_db_url: str
    trackcrow_db_url: str
    smashdiary_db_url: str
    db_dump_dir: str = Field(min_length=1)


class RestoreDbTestSettings(BackupArtifactSettings):
    """Settings required by the DB restore verification script."""

    restore_pg_image: str
    restore_pg_password: str
    restore_timeout_seconds: int
    restore_temp_dir: str
    vidwiz_restore_test_query: str
    vidwiz_restore_expected_output: str
    trackcrow_restore_test_query: str
    trackcrow_restore_expected_output: str
    smashdiary_restore_test_query: str
    smashdiary_restore_expected_output: str


class BackupGdriveSettings(ScriptNotificationSettings):
    """Settings required by the Google Drive backup script."""

    gdrive_source: str
    gdrive_destination: str
    gdrive_folders: list[str]

    @model_validator(mode="before")
    @classmethod
    def _normalize_folders(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        folders = value.get("gdrive_folders")
        if isinstance(folders, str):
            value["gdrive_folders"] = [
                item.strip() for item in folders.split(",") if item.strip()
            ]
        return value


class ShikariSettings(RuntimeSettings):
    """Settings required by the Shikari visualization script."""

    shikari_db_path: str
    shikari_sessions_path: str
    shikari_outputs_path: str
    shikari_default_theme: str
    shikari_default_output_format: str


# Settings entrypoints
def get_api_settings() -> ApiSettings:
    """Return API settings."""
    return ApiSettings.model_validate(_build_payload(API_RUNTIME_CONFIG_KEYS))


def get_mcp_settings() -> McpSettings:
    """Return MCP server settings."""
    return McpSettings.model_validate(_build_payload(MCP_RUNTIME_CONFIG_KEYS))


def get_cloudflare_settings() -> CloudflareSettings:
    """Return Cloudflare integration settings."""
    return CloudflareSettings.model_validate(_build_payload(COMMON_CONFIG_KEYS))


def get_google_tasks_settings() -> GoogleTasksSettings:
    """Return Google Tasks integration settings."""
    return GoogleTasksSettings.model_validate(_build_payload(COMMON_CONFIG_KEYS))


def get_notion_settings() -> NotionSettings:
    """Return Notion integration settings."""
    return NotionSettings.model_validate(_build_payload(COMMON_CONFIG_KEYS))


def get_backup_db_settings() -> BackupDbSettings:
    """Return DB backup settings."""
    return BackupDbSettings.model_validate(_build_payload(BACKUP_DB_RUNTIME_CONFIG_KEYS))


def get_backup_gdrive_settings() -> BackupGdriveSettings:
    """Return GDrive backup settings."""
    return BackupGdriveSettings.model_validate(_build_payload(BACKUP_GDRIVE_RUNTIME_CONFIG_KEYS))


def get_restore_db_test_settings() -> RestoreDbTestSettings:
    """Return DB restore verification settings."""
    return RestoreDbTestSettings.model_validate(_build_payload(RESTORE_DB_TEST_RUNTIME_CONFIG_KEYS))


def get_recording_alert_settings() -> NotificationSettings | None:
    """Read only the settings needed for personal recording alerts."""
    values = _load_repo_config_values(COMMON_CONFIG_KEYS - {"WHATSAPP_TARGET_FAMILY"})
    values |= {key: value for key, value in _collect_env_values().items() if key in SMTP_ENV_KEYS}
    settings = ScriptNotificationSettings.model_validate(
        {key.lower(): value for key, value in values.items()}
    )
    if not settings.whatsapp_enabled:
        return None
    notifications = settings.notification_settings()
    if not re.fullmatch(r"[0-9]+@(?:s\.whatsapp\.net|lid)", notifications.whatsapp.target):
        raise ValueError("Recording alerts require a personal WhatsApp contact JID")
    return notifications


def get_shikari_settings() -> ShikariSettings:
    """Return Shikari visualization settings."""
    return ShikariSettings.model_validate(_build_payload(SHIKARI_RUNTIME_CONFIG_KEYS))
