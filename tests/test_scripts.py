"""Tests for script configuration behavior."""

import copy
import contextlib
import io
import re
import subprocess
from pathlib import Path
import runpy
import stat

import pytest

from scripts.cloudflare_dns import main as cloudflare_dns_main
from scripts.cloudflare_zones import main as cloudflare_zones_main
from scripts.google_tasks_auth import main as google_tasks_auth_main
from scripts.backup_dbs import main as backup_dbs_main
from scripts.backup_gdrive import main as backup_gdrive_main
from scripts.restore_dbs_test import main as restore_dbs_test_main
from scripts.backup_dbs.main import (
    FAILED_RUN_MARKER,
    _dispatch_notifications,
    build_db_map,
    run_pg_dump,
    split_db_password,
)
from scripts.backup_gdrive.main import (
    _build_whatsapp_summary,
    _dispatch_notifications as dispatch_gdrive_notifications,
)
from scripts.restore_dbs_test.main import (
    _dispatch_notifications as dispatch_restore_notifications,
)
from scripts.restore_dbs_test.main import (
    _build_whatsapp_summary as build_restore_whatsapp_summary,
)
from scripts.restore_dbs_test.main import (
    build_restore_db_map,
    create_restore_run_dir,
    latest_key,
    restore_db,
    wait_ready,
)
from shared.logging.setup import setup_logging
from shared.notifications.notify import Delivery
from shared.notifications.whatsapp import SendStatus
from shared.settings import (
    BackupDbSettings,
    BackupGdriveSettings,
    RestoreDbTestSettings,
)

_EXAMPLE_CONFIG_PATH = Path(__file__).resolve().parents[1] / "app" / "config" / "config.example.py"
_BASE_CONFIG = runpy.run_path(str(_EXAMPLE_CONFIG_PATH))["CONFIG"]
_WACLI_SOCKET = "/tmp/wacli-test.sock"
_PERSONAL_TARGET = "15550001111@s.whatsapp.net"


def _runtime_kwargs(**overrides):
    cfg = copy.deepcopy(_BASE_CONFIG)
    data = {
        "log_level": cfg["LOG_LEVEL"],
        "log_format": cfg["LOG_FORMAT"],
        "log_date_format": cfg["LOG_DATE_FORMAT"],
        "log_file": cfg["LOG_FILE"],
        "email_enabled": cfg["EMAIL_ENABLED"],
        "whatsapp_enabled": cfg["WHATSAPP_ENABLED"],
        "whatsapp_socket_path": cfg["WHATSAPP_SOCKET_PATH"],
        "whatsapp_target_family": cfg["WHATSAPP_TARGET_FAMILY"],
        "whatsapp_target_personal": cfg["WHATSAPP_TARGET_PERSONAL"],
        "whatsapp_timeout_seconds": cfg["WHATSAPP_TIMEOUT_SECONDS"],
        "notification_email_recipient": "owner@example.com",
        "smtp_email": "smtp@example.com",
        "smtp_app_password": "secret-password",
        "smtp_host": "smtp.example.com",
        "smtp_port": 465,
    }
    data.update(overrides)
    return data


def _backup_db_settings(**overrides) -> BackupDbSettings:
    defaults = {
        "vidwiz_db_url": "postgres://vidwiz",
        "trackcrow_db_url": "postgres://trackcrow",
        "smashdiary_db_url": "postgres://smashdiary",
        "db_dump_dir": "data/db-dumps",
        "whatsapp_enabled": True,
        "whatsapp_socket_path": _WACLI_SOCKET,
        "whatsapp_target_personal": _PERSONAL_TARGET,
        "backup_bucket": "my-bucket",
        "vidwiz_s3_prefix": "db/vidwiz",
        "trackcrow_s3_prefix": "db/trackcrow",
        "smashdiary_s3_prefix": "db/smashdiary",
        "vidwiz_dump_filename": "vidwiz-custom",
        "trackcrow_dump_filename": "trackcrow-custom",
        "smashdiary_dump_filename": "smashdiary-custom",
    }
    defaults.update(overrides)
    return BackupDbSettings(
        **_runtime_kwargs(**defaults),
        aws_access_key="ak",
        aws_secret_access_key="sk",
    )


def _backup_gdrive_settings(**overrides) -> BackupGdriveSettings:
    defaults = {
        "whatsapp_enabled": True,
        "whatsapp_socket_path": _WACLI_SOCKET,
        "whatsapp_target_personal": _PERSONAL_TARGET,
    }
    defaults.update(overrides)
    return BackupGdriveSettings(
        **_runtime_kwargs(**defaults),
        gdrive_source="personal-drive",
        gdrive_destination="dwaar-s3:dwaar/backups/gdrive",
        gdrive_folders=["folder-1"],
    )


def _restore_db_test_settings(**overrides) -> RestoreDbTestSettings:
    defaults = {
        "whatsapp_enabled": True,
        "whatsapp_socket_path": _WACLI_SOCKET,
        "whatsapp_target_personal": _PERSONAL_TARGET,
        "backup_bucket": "my-bucket",
        "vidwiz_s3_prefix": "db/vidwiz",
        "trackcrow_s3_prefix": "db/trackcrow",
        "smashdiary_s3_prefix": "db/smashdiary",
        "vidwiz_dump_filename": "vidwiz-custom",
        "trackcrow_dump_filename": "trackcrow-custom",
        "smashdiary_dump_filename": "smashdiary-custom",
        "restore_pg_image": "postgres:15",
        "restore_pg_password": "postgres",
        "restore_timeout_seconds": 60,
        "restore_temp_dir": "data/restore-db-tests",
        "vidwiz_restore_test_query": "SELECT * FROM videos",
        "vidwiz_restore_expected_output": "video-result",
        "trackcrow_restore_test_query": 'SELECT * FROM "Transaction"',
        "trackcrow_restore_expected_output": "store-result",
        "smashdiary_restore_test_query": "SELECT 1",
        "smashdiary_restore_expected_output": "1",
    }
    defaults.update(overrides)
    return RestoreDbTestSettings(
        **_runtime_kwargs(**defaults),
        aws_access_key="ak",
        aws_secret_access_key="sk",
    )


def test_build_db_map_uses_settings_values() -> None:
    settings = _backup_db_settings(
        backup_bucket="my-bucket",
        vidwiz_s3_prefix="db/vidwiz",
        trackcrow_s3_prefix="db/trackcrow",
        smashdiary_s3_prefix="db/smashdiary",
        vidwiz_dump_filename="vidwiz-custom",
        trackcrow_dump_filename="trackcrow-custom",
        smashdiary_dump_filename="smashdiary-custom",
    )

    db_map = build_db_map(settings)

    assert db_map["vidwiz"]["s3_bucket"] == "my-bucket"
    assert db_map["vidwiz"]["s3_prefix"] == "db/vidwiz"
    assert db_map["vidwiz"]["filename"] == "vidwiz-custom"
    assert db_map["trackcrow"]["s3_prefix"] == "db/trackcrow"
    assert db_map["trackcrow"]["filename"] == "trackcrow-custom"
    assert db_map["smashdiary"]["s3_prefix"] == "db/smashdiary"
    assert db_map["smashdiary"]["filename"] == "smashdiary-custom"
    assert db_map["vidwiz"]["extensions"] == ("pg_trgm", "vector")
    assert db_map["trackcrow"]["extensions"] == ()
    assert db_map["smashdiary"]["extensions"] == ()
    assert db_map["vidwiz"]["schemas"] == ("public",)
    assert db_map["trackcrow"]["schemas"] == ("public",)
    assert db_map["smashdiary"]["schemas"] == ("public", "drizzle")


NEW_DUMP = "new\n-- PostgreSQL database dump complete\n"


def _fake_pg_dump(monkeypatch, *, returncode: int = 0, stderr: str = "", body: str = NEW_DUMP):
    """Replace pg_dump, and return the recorded (command, options) calls."""
    calls: list[tuple[list[str], dict]] = []

    def fake_run(command: list[str], **options) -> subprocess.CompletedProcess:
        calls.append((command, options))
        out_file = next(arg for arg in command if arg.startswith("--file="))
        Path(out_file.removeprefix("--file=")).write_text(body, encoding="utf-8")
        return subprocess.CompletedProcess(command, returncode, stderr=stderr)

    monkeypatch.setattr("scripts.backup_dbs.main.subprocess.run", fake_run)
    return calls


def test_run_pg_dump_includes_named_schemas_and_extensions(monkeypatch, tmp_path: Path) -> None:
    calls = _fake_pg_dump(monkeypatch)

    run_pg_dump(
        tmp_path / "backup.sql", "postgresql://db/app", ("pg_trgm",), ("public", "drizzle")
    )
    run_pg_dump(tmp_path / "plain.sql", "postgresql://db/app")

    assert "--schema=public" in calls[0][0]
    assert "--schema=drizzle" in calls[0][0]
    assert "--extension=pg_trgm" in calls[0][0]
    assert [arg for arg in calls[1][0] if arg.startswith("--schema")] == ["--schema=public"]
    assert not any(arg.startswith("--extension") for arg in calls[1][0])


@pytest.mark.parametrize(
    ("url", "safe_url", "password"),
    [
        (
            "postgresql://user:p%40ss%2Fw%25rd@db.example:5432/app?sslmode=require",
            "postgresql://user@db.example:5432/app?sslmode=require",
            "p@ss/w%rd",
        ),
        ("postgres://user:a?b#c:d$e'f@db/app", "postgres://user@db/app", "a?b#c:d$e'f"),
        ("postgresql://us%40er:p+w@[::1]/app", "postgresql://us%40er@[::1]/app", "p+w"),
        (
            "postgresql://db/app?user=u&password=p%26w&sslmode=verify-full",
            "postgresql://db/app?user=u&sslmode=verify-full",
            "p&w",
        ),
        ("postgresql://user:old@db/app?p%61ssword=new", "postgresql://user@db/app", "new"),
        ("postgresql://user@db/app? password=new", "postgresql://user@db/app", "new"),
        ("postgresql://user@db/app?password =new", "postgresql://user@db/app", "new"),
        ("postgresql://user@db/app", "postgresql://user@db/app", None),
        ("postgresql:///app?host=/run/pg", "postgresql:///app?host=/run/pg", None),
    ],
)
def test_split_db_password(url: str, safe_url: str, password: str | None) -> None:
    assert split_db_password(url) == (safe_url, password)


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://user:top@secret@db/app",
        "postgresql://user:top/secret@db/app",
        "postgresql://user:1@db/app?sslpassword=secret",
        "host=db user=user password=secret",
        "mysql://user:secret@db/app",
    ],
)
def test_split_db_password_rejects_unsafe_urls_without_quoting_them(url: str) -> None:
    with pytest.raises(ValueError) as error:
        split_db_password(url)

    assert "secret" not in str(error.value)
    assert "top" not in str(error.value)


def test_cloudflare_zones_main_prints_json(monkeypatch, runtime_config) -> None:
    runtime_config()
    monkeypatch.setattr("scripts.cloudflare_zones.main.setup_logging", lambda *_: None)
    monkeypatch.setattr(
        "scripts.cloudflare_zones.main.list_zones",
        lambda **_kwargs: {
            "success": True,
            "count": 1,
            "filters": {"page": 1, "per_page": 20},
            "zones": [{"id": "zone-1", "name": "example.com"}],
        },
    )
    monkeypatch.setattr("sys.argv", ["cloudflare-zones", "list", "--json"])

    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        result = cloudflare_zones_main.main()

    assert result == 0
    assert '"name": "example.com"' in stdout.getvalue()


def test_cloudflare_dns_main_returns_1_on_validation_error(monkeypatch, runtime_config) -> None:
    runtime_config()
    monkeypatch.setattr("scripts.cloudflare_dns.main.setup_logging", lambda *_: None)
    monkeypatch.setattr("sys.argv", ["cloudflare-dns", "list", "--zone-id", "z1", "--zone-name", "example.com"])

    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        result = cloudflare_dns_main.main()

    assert result == 1
    assert "exactly one of zone_id or zone_name" in stderr.getvalue()


def test_google_tasks_auth_main_prints_success_message(
    monkeypatch, runtime_config, test_workspace: Path
) -> None:
    runtime_config()
    token_path = test_workspace / "google-token.json"
    monkeypatch.setenv("GOOGLE_TASKS_TOKEN_PATH", str(token_path))
    monkeypatch.setattr("scripts.google_tasks_auth.main.setup_logging", lambda *_: None)
    monkeypatch.setattr(
        "scripts.google_tasks_auth.main.run_google_tasks_oauth_bootstrap",
        lambda **_kwargs: token_path,
    )
    monkeypatch.setattr("sys.argv", ["google-tasks-auth"])

    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        result = google_tasks_auth_main.main()

    assert result == 0
    assert str(token_path) in stdout.getvalue()


def test_google_tasks_auth_main_returns_1_on_failure(monkeypatch, runtime_config) -> None:
    runtime_config()
    monkeypatch.setattr("scripts.google_tasks_auth.main.setup_logging", lambda *_: None)
    monkeypatch.setattr(
        "scripts.google_tasks_auth.main.run_google_tasks_oauth_bootstrap",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr("sys.argv", ["google-tasks-auth"])

    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        result = google_tasks_auth_main.main()

    assert result == 1
    assert "Failed to authorize Google Tasks" in stderr.getvalue()


def test_google_tasks_auth_main_supports_headless_flag(monkeypatch, runtime_config) -> None:
    runtime_config()
    monkeypatch.setattr("scripts.google_tasks_auth.main.setup_logging", lambda *_: None)
    monkeypatch.setattr(
        "scripts.google_tasks_auth.main.run_google_tasks_oauth_bootstrap",
        lambda **kwargs: kwargs["settings"].token_path() if kwargs["headless"] else None,
    )
    monkeypatch.setattr("sys.argv", ["google-tasks-auth", "--headless"])

    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        result = google_tasks_auth_main.main()

    assert result == 0


def test_build_restore_db_map_uses_inherited_and_restore_values() -> None:
    settings = _restore_db_test_settings()

    db_map = build_restore_db_map(settings)

    assert db_map["vidwiz"]["s3_bucket"] == "my-bucket"
    assert db_map["vidwiz"]["filename"] == "vidwiz-custom"
    assert db_map["vidwiz"]["test_query"] == "SELECT * FROM videos"
    assert db_map["trackcrow"]["s3_prefix"] == "db/trackcrow"
    assert db_map["trackcrow"]["expected_output"] == "store-result"
    assert db_map["smashdiary"]["s3_prefix"] == "db/smashdiary"
    assert db_map["smashdiary"]["expected_output"] == "1"


def test_latest_key_prefers_newest_timestamp() -> None:
    class FakePaginator:
        def paginate(self, **_kwargs):
            return [
                {"Contents": [{"Key": "db/vidwiz/vidwiz-custom-1710000000.sql"}]},
                {
                    "Contents": [
                        {"Key": "db/vidwiz/vidwiz-custom-1710000020.sql"},
                        {"Key": "db/vidwiz/not-a-backup.txt"},
                    ]
                },
            ]

    class FakeS3Client:
        def get_paginator(self, name: str):
            assert name == "list_objects_v2"
            return FakePaginator()

    assert latest_key(FakeS3Client(), "my-bucket", "db/vidwiz") == "db/vidwiz/vidwiz-custom-1710000020.sql"


def test_create_restore_run_dir_creates_unique_child_under_temp_root(
    monkeypatch, test_workspace: Path
) -> None:
    temp_root = test_workspace / "data" / "restore-db-tests"
    monkeypatch.setattr("scripts.restore_dbs_test.main.time.time", lambda: 1715660000)
    monkeypatch.setattr("scripts.restore_dbs_test.main.secrets.token_hex", lambda _n: "deadbeef")

    run_dir = create_restore_run_dir(temp_root)

    assert run_dir == temp_root / "1715660000-deadbeef"
    assert run_dir.is_dir()
    assert run_dir.parent == temp_root
    assert re.fullmatch(r"\d{10}-[0-9a-f]{8}", run_dir.name)


def test_wait_ready_waits_for_final_postgres_process(monkeypatch) -> None:
    observed: list[list[str]] = []
    pid_one_names = iter(["bash\n", "postgres\n"])

    def fake_run(command: list[str], **_kwargs):
        observed.append(command)
        if command[-2:] == ["cat", "/proc/1/comm"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout=next(pid_one_names),
            )
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr("scripts.restore_dbs_test.main.subprocess.run", fake_run)
    monkeypatch.setattr("scripts.restore_dbs_test.main.time.sleep", lambda _seconds: None)

    wait_ready("restore-test-vidwiz", timeout=30)

    pid_checks = [command for command in observed if command[-2:] == ["cat", "/proc/1/comm"]]
    assert len(pid_checks) == 2
    assert observed[-1][-3:] == ["pg_isready", "-U", "postgres"]


def test_restore_db_uses_absolute_readonly_bind_mount_for_relative_temp_dir(
    monkeypatch, test_workspace: Path
) -> None:
    settings = _restore_db_test_settings(restore_pg_password="restore-super-secret")
    dump_path = (
        test_workspace
        / "data"
        / "restore-db-tests"
        / "1715660000-deadbeef"
        / "vidwiz"
        / "vidwiz-custom-1710000020.sql"
    )
    observed: list[list[str]] = []
    docker_run_env: dict[str, str] = {}

    monkeypatch.setattr("scripts.restore_dbs_test.main.wait_ready", lambda *_: None)

    def fake_run(cmd, **kwargs):
        observed.append(cmd)
        if cmd[:3] == ["docker", "run", "-d"]:
            docker_run_env.update(kwargs["env"])
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    monkeypatch.setattr("scripts.restore_dbs_test.main.subprocess.run", fake_run)

    container = restore_db("vidwiz", dump_path, settings)

    assert container == "restore-test-vidwiz"
    docker_run_cmd = observed[1]
    mount_arg = docker_run_cmd[docker_run_cmd.index("--mount") + 1]
    restore_cmd = observed[3]

    assert "--mount" in docker_run_cmd
    assert docker_run_cmd[docker_run_cmd.index("--name") + 1] == "restore-test-vidwiz"
    assert mount_arg == f"type=bind,src={dump_path.parent.resolve()},dst=/backups,readonly"
    assert "POSTGRES_PASSWORD" in docker_run_cmd
    assert all(settings.restore_pg_password not in arg for arg in docker_run_cmd)
    assert docker_run_env["POSTGRES_PASSWORD"] == settings.restore_pg_password
    assert restore_cmd[restore_cmd.index("-v") + 1] == "ON_ERROR_STOP=1"


def test_setup_logging_defaults_without_validation_error(monkeypatch) -> None:
    observed = {"called": False}

    monkeypatch.setattr("shared.logging.setup.os.makedirs", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        "shared.logging.setup.logging.config.dictConfig",
        lambda _cfg: observed.__setitem__("called", True),
    )

    setup_logging()

    assert observed["called"] is True


def test_setup_logging_can_disable_file_handler(monkeypatch) -> None:
    observed: dict[str, object] = {}

    monkeypatch.setattr(
        "shared.logging.setup.logging.config.dictConfig",
        lambda config: observed.update(config),
    )

    setup_logging(include_file=False)

    assert observed["root"]["handlers"] == ["console"]
    assert "file" not in observed["handlers"]


def test_dispatch_notifications_sends_whatsapp_summary(monkeypatch) -> None:
    settings = _backup_db_settings(
        backup_bucket=_BASE_CONFIG["BACKUP_BUCKET"],
        vidwiz_s3_prefix=_BASE_CONFIG["VIDWIZ_S3_PREFIX"],
        trackcrow_s3_prefix=_BASE_CONFIG["TRACKCROW_S3_PREFIX"],
        smashdiary_s3_prefix=_BASE_CONFIG["SMASHDIARY_S3_PREFIX"],
        vidwiz_dump_filename=_BASE_CONFIG["VIDWIZ_DUMP_FILENAME"],
        trackcrow_dump_filename=_BASE_CONFIG["TRACKCROW_DUMP_FILENAME"],
        smashdiary_dump_filename=_BASE_CONFIG["SMASHDIARY_DUMP_FILENAME"],
    )

    messages: list[str] = []

    def _notify(message, _settings):
        messages.append(message)
        return Delivery(SendStatus.ACCEPTED, "whatsapp")

    monkeypatch.setattr("scripts.backup_dbs.main.notify", _notify)

    assert _dispatch_notifications(
        settings=settings,
        title="DB Backup Failed",
        output_lines=["Backup complete for vidwiz", "Backup failed for trackcrow: boom"],
        success=False,
    )

    assert messages == [
        "DB Backup Failed (FAILED)\nBackup complete for vidwiz\nBackup failed for trackcrow: boom"
    ]


def test_restore_dispatch_notifications_sends_whatsapp_summary(monkeypatch) -> None:
    settings = _restore_db_test_settings()
    calls = {"wa": 0}

    monkeypatch.setattr("scripts.restore_dbs_test.main.notify", lambda *_: calls.__setitem__("wa", calls["wa"] + 1))

    dispatch_restore_notifications(
        settings=settings,
        title="DB Restore Verification Success",
        output_lines=["Restore verification passed for vidwiz"],
        success=True,
    )

    assert calls["wa"] == 1


def test_dispatch_notifications_skip_whatsapp_when_disabled(monkeypatch) -> None:
    calls = {"db": 0, "gdrive": 0, "restore": 0}

    monkeypatch.setattr(
        "scripts.backup_dbs.main.notify",
        lambda *_: calls.__setitem__("db", calls["db"] + 1),
    )
    monkeypatch.setattr(
        "scripts.backup_gdrive.main.notify",
        lambda *_: calls.__setitem__("gdrive", calls["gdrive"] + 1),
    )
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main.notify",
        lambda *_: calls.__setitem__("restore", calls["restore"] + 1),
    )

    disabled = {
        "whatsapp_enabled": False,
        "whatsapp_socket_path": None,
        "whatsapp_target_personal": None,
    }
    _dispatch_notifications(
        settings=_backup_db_settings(**disabled),
        title="DB Backup Success",
        output_lines=["Backup complete for vidwiz"],
        success=True,
    )
    dispatch_gdrive_notifications(
        settings=_backup_gdrive_settings(**disabled),
        title="GDrive Backup Success",
        output_lines=["Backup completed successfully"],
        success=True,
    )
    dispatch_restore_notifications(
        settings=_restore_db_test_settings(**disabled),
        title="DB Restore Verification Success",
        output_lines=["Restore verification passed for vidwiz"],
        success=True,
    )

    assert calls == {"db": 0, "gdrive": 0, "restore": 0}


def test_dispatch_notifications_logs_failure(monkeypatch, caplog) -> None:
    settings = _backup_db_settings()

    def _raise_error(*_args) -> None:
        raise RuntimeError("no channel")

    monkeypatch.setattr("scripts.backup_dbs.main.notify", _raise_error)

    _dispatch_notifications(
        settings=settings,
        title="DB Backup Failed",
        output_lines=["Backup failed for vidwiz"],
        success=False,
    )

    assert "Failed to dispatch backup notification" in caplog.text


def test_build_whatsapp_summary_is_concise() -> None:
    output_lines = [
        ">>> rclone copy a b",
        "noise line 1",
        "noise line 2",
        "Backup completed successfully",
    ]

    summary = _build_whatsapp_summary("GDrive Backup Success", output_lines, success=True)

    assert "GDrive Backup Success (SUCCESS)" in summary
    assert len(summary.splitlines()) <= 6


def test_restore_whatsapp_summary_is_concise() -> None:
    output_lines = [
        "noise line 1",
        "Restore verification passed for vidwiz",
        "Restore verification failed for trackcrow: boom",
    ]

    summary = build_restore_whatsapp_summary(
        "DB Restore Verification Failed",
        output_lines,
        success=False,
    )

    assert "DB Restore Verification Failed (FAILED)" in summary
    assert len(summary.splitlines()) <= 4


def test_backup_dbs_main_exit_code_and_notification_title(monkeypatch, tmp_path: Path) -> None:
    settings = _backup_db_settings(db_dump_dir=str(tmp_path))
    observed: dict[str, object] = {}

    monkeypatch.setattr("scripts.backup_dbs.main.get_backup_db_settings", lambda: settings)
    monkeypatch.setattr(
        "scripts.backup_dbs.main.setup_logging", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        "scripts.backup_dbs.main.build_db_map",
        lambda *_: {
            "vidwiz": {
                "url": "postgres://vidwiz",
                "filename": "vidwiz-custom",
                "s3_bucket": "my-bucket",
                "s3_prefix": "db/vidwiz",
                "schemas": ("public",),
                "extensions": (),
            }
        },
    )
    monkeypatch.setattr("scripts.backup_dbs.main.run_pg_dump", lambda *_: None)
    monkeypatch.setattr("scripts.backup_dbs.main.sanity_check", lambda *_: None)
    monkeypatch.setattr("scripts.backup_dbs.main.upload_to_s3", lambda **_: None)
    monkeypatch.setattr("scripts.backup_dbs.main.teardown", lambda *_: None)
    monkeypatch.setattr(
        "scripts.backup_dbs.main._dispatch_notifications",
        lambda **kwargs: observed.update(kwargs),
    )

    fail_dump = RuntimeError("boom")
    monkeypatch.setattr(
        "scripts.backup_dbs.main.run_pg_dump",
        lambda *_: (_ for _ in ()).throw(fail_dump),
    )
    exit_code = backup_dbs_main.main()

    assert exit_code == 1
    assert observed["success"] is False
    assert observed["title"] == "DB Backup Failed"

    observed.clear()
    monkeypatch.setattr("scripts.backup_dbs.main.run_pg_dump", lambda *_: None)
    exit_code = backup_dbs_main.main()

    assert exit_code == 0
    assert observed["success"] is True
    assert observed["title"] == "DB Backup Recovered"


def test_run_pg_dump_passes_password_only_through_environment(
    monkeypatch, tmp_path: Path, caplog
) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "other")
    calls = _fake_pg_dump(
        monkeypatch, returncode=2, stderr='pg_dump: error: rejected "top secret" for user'
    )

    with caplog.at_level("DEBUG"), pytest.raises(RuntimeError) as error:
        run_pg_dump(tmp_path / "backup.sql", "postgresql://user:top%20secret@db.example/app")

    command, options = calls[0]
    assert str(error.value) == "pg_dump failed with exit code 2"
    assert options["env"]["PGPASSWORD"] == "top secret"
    assert "AWS_SECRET_ACCESS_KEY" not in options["env"]
    assert "--dbname=postgresql://user@db.example/app" in command
    assert not any("secret" in arg for arg in command)
    assert 'rejected "[redacted]" for user' in caplog.text
    assert "secret" not in caplog.text


def _run_backup_main(
    monkeypatch,
    settings: BackupDbSettings,
    upload=lambda **_: None,
    delivery=Delivery(SendStatus.ACCEPTED, "whatsapp"),
):
    """Run the job with a fake upload and notifier, and return (exit code, messages)."""
    messages: list[str] = []
    monkeypatch.setattr("scripts.backup_dbs.main.get_backup_db_settings", lambda: settings)
    monkeypatch.setattr("scripts.backup_dbs.main.setup_logging", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("scripts.backup_dbs.main.upload_to_s3", upload)

    def _notify(message, _settings):
        messages.append(message)
        return delivery

    monkeypatch.setattr("scripts.backup_dbs.main.notify", _notify)
    return backup_dbs_main.main(), messages


def test_backup_dbs_main_is_quiet_until_a_failure_and_reports_recovery_once(
    monkeypatch, tmp_path: Path
) -> None:
    settings = _backup_db_settings(db_dump_dir=str(tmp_path))
    marker = tmp_path / FAILED_RUN_MARKER

    _fake_pg_dump(monkeypatch)
    assert _run_backup_main(monkeypatch, settings) == (0, [])

    _fake_pg_dump(monkeypatch, returncode=1)
    for _ in range(2):
        exit_code, messages = _run_backup_main(monkeypatch, settings)
        assert exit_code == 1
        assert messages[0].startswith("DB Backup Failed (FAILED)")
        assert marker.exists()

    # Nobody got the recovery message, so the next good run sends it again.
    _fake_pg_dump(monkeypatch)
    undelivered = Delivery(SendStatus.FAILED)
    exit_code, messages = _run_backup_main(monkeypatch, settings, delivery=undelivered)
    assert exit_code == 0
    assert messages[0].startswith("DB Backup Recovered (SUCCESS)")
    assert marker.exists()

    exit_code, messages = _run_backup_main(monkeypatch, settings)
    assert exit_code == 0
    assert len(messages) == 1
    assert not marker.exists()
    assert _run_backup_main(monkeypatch, settings) == (0, [])


def test_backup_dbs_main_stays_successful_when_the_marker_cannot_be_cleared(
    monkeypatch, tmp_path: Path
) -> None:
    (tmp_path / FAILED_RUN_MARKER).touch()

    def _refuse(self, missing_ok=False):
        raise PermissionError("read-only")

    _fake_pg_dump(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(backup_dbs_main.Path, "unlink", _refuse)
        exit_code, messages = _run_backup_main(
            patch, _backup_db_settings(db_dump_dir=str(tmp_path))
        )
    assert exit_code == 0
    assert [message.splitlines()[0] for message in messages] == ["DB Backup Recovered (SUCCESS)"]


def test_backup_dbs_main_keeps_newest_dumps_owner_only(monkeypatch, tmp_path: Path) -> None:
    dump_dir = tmp_path / "db-dumps"
    dump_dir.mkdir(mode=0o755)
    old_dump = dump_dir / "vidwiz-custom.sql"
    old_dump.write_text("old", encoding="utf-8")
    old_dump.chmod(0o644)
    _fake_pg_dump(monkeypatch)
    uploads: list[tuple[str, str]] = []

    exit_code, _ = _run_backup_main(
        monkeypatch,
        _backup_db_settings(db_dump_dir=str(dump_dir)),
        lambda **kwargs: uploads.append(
            (kwargs["local_file"].name, kwargs["local_file"].read_text(encoding="utf-8"))
        ),
    )

    names = ["smashdiary-custom.sql", "trackcrow-custom.sql", "vidwiz-custom.sql"]
    assert exit_code == 0
    assert sorted(uploads) == [(name, NEW_DUMP) for name in names]
    assert sorted(path.name for path in dump_dir.iterdir()) == names
    assert stat.S_IMODE(dump_dir.stat().st_mode) == 0o700
    for name in names:
        assert (dump_dir / name).read_text(encoding="utf-8") == NEW_DUMP
        assert stat.S_IMODE((dump_dir / name).stat().st_mode) == 0o600


@pytest.mark.parametrize("dump", [{"returncode": 1, "body": "partial"}, {"body": ""}, {"body": "cut short"}])
def test_backup_dbs_main_keeps_last_good_dump_when_dump_fails(
    monkeypatch, tmp_path: Path, dump: dict
) -> None:
    old_dump = tmp_path / "vidwiz-custom.sql"
    old_dump.write_text("old", encoding="utf-8")
    _fake_pg_dump(monkeypatch, **dump)
    uploads: list[dict] = []

    exit_code, messages = _run_backup_main(
        monkeypatch,
        _backup_db_settings(db_dump_dir=str(tmp_path)),
        lambda **kwargs: uploads.append(kwargs),
    )

    assert exit_code == 1
    assert uploads == []
    assert old_dump.read_text(encoding="utf-8") == "old"
    assert set(tmp_path.iterdir()) == {old_dump, tmp_path / FAILED_RUN_MARKER}
    assert "Backup failed for vidwiz" in messages[0]


def test_backup_dbs_main_keeps_new_dump_when_upload_fails(monkeypatch, tmp_path: Path) -> None:
    old_dump = tmp_path / "vidwiz-custom.sql"
    old_dump.write_text("old", encoding="utf-8")
    _fake_pg_dump(monkeypatch)

    def fail_upload(**_kwargs) -> None:
        raise RuntimeError("bucket unavailable")

    exit_code, messages = _run_backup_main(
        monkeypatch, _backup_db_settings(db_dump_dir=str(tmp_path)), fail_upload
    )

    assert exit_code == 1
    assert old_dump.read_text(encoding="utf-8") == NEW_DUMP
    assert len(list(tmp_path.glob("*.sql"))) == 3
    assert (
        "Backup failed for vidwiz: upload failed, new dump kept on disk: bucket unavailable"
        in messages[0]
    )


@pytest.mark.parametrize("returncode", [0, 1])
def test_backup_dbs_main_never_exposes_passwords(
    monkeypatch, tmp_path: Path, caplog, capfd, returncode: int
) -> None:
    calls = _fake_pg_dump(
        monkeypatch, returncode=returncode, stderr="pg_dump: warning: fake/pass was refused"
    )
    settings = _backup_db_settings(
        db_dump_dir=str(tmp_path),
        vidwiz_db_url="postgresql://user:fake%2Fpass@db/app?sslmode=require",
        trackcrow_db_url="postgresql://db/app?user=user&password=fake%2Fpass",
        # Not percent-encoded, so rejected before pg_dump starts.
        smashdiary_db_url="postgresql://user:fake/pass@db/app",
    )

    with caplog.at_level("DEBUG"):
        exit_code, messages = _run_backup_main(monkeypatch, settings)

    assert exit_code == 1
    assert len(calls) == 2
    assert all(options["env"]["PGPASSWORD"] == "fake/pass" for _, options in calls)
    captured = capfd.readouterr()
    exposed = "\n".join(
        [caplog.text, captured.out, captured.err, *messages, *(a for c, _ in calls for a in c)]
    )
    assert "Backup failed for smashdiary" in exposed
    for text in ("fake/pass", "fake%2Fpass", "fake"):
        assert text not in exposed


def test_backup_dbs_main_uses_console_only_logging(monkeypatch, tmp_path: Path) -> None:
    settings = _backup_db_settings(db_dump_dir=str(tmp_path))
    logging_calls: list[tuple[object, bool]] = []

    monkeypatch.setattr("scripts.backup_dbs.main.get_backup_db_settings", lambda: settings)
    monkeypatch.setattr(
        "scripts.backup_dbs.main.setup_logging",
        lambda logging_settings=None, include_file=True: logging_calls.append(
            (logging_settings, include_file)
        ),
    )
    monkeypatch.setattr("scripts.backup_dbs.main.build_db_map", lambda *_: {})
    monkeypatch.setattr("scripts.backup_dbs.main.teardown", lambda *_: None)
    monkeypatch.setattr("scripts.backup_dbs.main._dispatch_notifications", lambda **_: None)

    assert backup_dbs_main.main() == 0
    assert logging_calls == [(settings.logging_settings(), False)]


def test_backup_gdrive_main_exit_codes(monkeypatch) -> None:
    settings = _backup_gdrive_settings()
    monkeypatch.setattr("scripts.backup_gdrive.main.get_backup_gdrive_settings", lambda: settings)
    monkeypatch.setattr(
        "scripts.backup_gdrive.main.setup_logging", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr("scripts.backup_gdrive.main.notify", lambda *_: None)

    monkeypatch.setattr(
        "scripts.backup_gdrive.main.subprocess.run",
        lambda *_, **__: (_ for _ in ()).throw(
            subprocess.CalledProcessError(returncode=1, cmd=["rclone", "copy"])
        ),
    )
    assert backup_gdrive_main.main() == 1

    monkeypatch.setattr(
        "scripts.backup_gdrive.main.subprocess.run",
        lambda *_, **__: subprocess.CompletedProcess(args=["rclone", "copy"], returncode=0),
    )
    exit_code = backup_gdrive_main.main()
    assert exit_code == 0


def test_backup_gdrive_main_uses_console_only_logging(monkeypatch) -> None:
    settings = _backup_gdrive_settings()
    logging_calls: list[tuple[object, bool]] = []

    monkeypatch.setattr("scripts.backup_gdrive.main.get_backup_gdrive_settings", lambda: settings)
    monkeypatch.setattr(
        "scripts.backup_gdrive.main.setup_logging",
        lambda logging_settings=None, include_file=True: logging_calls.append(
            (logging_settings, include_file)
        ),
    )
    monkeypatch.setattr(
        "scripts.backup_gdrive.main.subprocess.run",
        lambda *_, **__: subprocess.CompletedProcess(args=["rclone", "copy"], returncode=0),
    )
    monkeypatch.setattr("scripts.backup_gdrive.main._dispatch_notifications", lambda **_: None)

    assert backup_gdrive_main.main() == 0
    assert logging_calls == [(settings.logging_settings(), False)]


def test_backup_dbs_main_top_level_failure_dispatches_notification(
    monkeypatch, tmp_path: Path
) -> None:
    settings = _backup_db_settings(db_dump_dir=str(tmp_path))
    observed: dict[str, object] = {}
    logging_calls: list[tuple[object, bool]] = []

    monkeypatch.setattr("scripts.backup_dbs.main.get_backup_db_settings", lambda: settings)
    monkeypatch.setattr(
        "scripts.backup_dbs.main.setup_logging",
        lambda logging_settings=None, include_file=True: logging_calls.append(
            (logging_settings, include_file)
        ),
    )
    monkeypatch.setattr(
        "scripts.backup_dbs.main.build_db_map",
        lambda *_: (_ for _ in ()).throw(RuntimeError("bootstrap boom")),
    )
    monkeypatch.setattr(
        "scripts.backup_dbs.main._dispatch_notifications",
        lambda **kwargs: observed.update(kwargs),
    )

    exit_code = backup_dbs_main.main()

    assert exit_code == 1
    assert observed["success"] is False
    assert observed["title"] == "DB Backup Failed"
    assert logging_calls == [(settings.logging_settings(), False), (None, False)]
    assert (tmp_path / FAILED_RUN_MARKER).exists()


def test_restore_dbs_test_main_exit_code_and_notification_title(monkeypatch) -> None:
    settings = _restore_db_test_settings()
    observed: dict[str, object] = {}
    run_dir = Path(settings.restore_temp_dir) / "1715660000-deadbeef"
    downloads: list[Path] = []

    monkeypatch.setattr("scripts.restore_dbs_test.main.get_restore_db_test_settings", lambda: settings)
    monkeypatch.setattr("scripts.restore_dbs_test.main.setup_logging", lambda *_: None)
    monkeypatch.setattr("scripts.restore_dbs_test.main.create_restore_run_dir", lambda *_: run_dir)
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main.build_restore_db_map",
        lambda *_: {
            "vidwiz": {
                "filename": "vidwiz-custom",
                "s3_bucket": "my-bucket",
                "s3_prefix": "db/vidwiz",
                "test_query": "SELECT 1",
                "expected_output": "1",
            }
        },
    )

    class FakeSession:
        def client(self, name: str):
            assert name == "s3"
            return object()

    monkeypatch.setattr("scripts.restore_dbs_test.main.boto3.Session", lambda **_: FakeSession())
    prefixes: list[str] = []

    def fake_latest_key(_client, _bucket: str, prefix: str) -> str:
        prefixes.append(prefix)
        return "db/vidwiz/vidwiz-custom-1710000020.sql"

    monkeypatch.setattr("scripts.restore_dbs_test.main.latest_key", fake_latest_key)
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main.download_backup",
        lambda *_args: downloads.append(_args[3]),
    )
    monkeypatch.setattr("scripts.restore_dbs_test.main.teardown", lambda *_: None)
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main._dispatch_notifications",
        lambda **kwargs: observed.update(kwargs),
    )

    fail_restore = RuntimeError("boom")
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main.restore_db",
        lambda *_: (_ for _ in ()).throw(fail_restore),
    )
    monkeypatch.setattr("scripts.restore_dbs_test.main.run_test_query", lambda *_: None)
    exit_code = restore_dbs_test_main.main()

    assert exit_code == 1
    assert observed["success"] is False
    assert observed["title"] == "DB Restore Verification Failed"
    assert downloads == [run_dir / "vidwiz" / "vidwiz-custom-1710000020.sql"]
    # Must not match a sibling folder with a longer name.
    assert prefixes == ["db/vidwiz/vidwiz-custom-"]

    observed.clear()
    downloads.clear()
    monkeypatch.setattr("scripts.restore_dbs_test.main.restore_db", lambda *_: "restore-test-vidwiz")
    exit_code = restore_dbs_test_main.main()

    assert exit_code == 0
    assert observed["success"] is True
    assert observed["title"] == "DB Restore Verification Success"
    assert downloads == [run_dir / "vidwiz" / "vidwiz-custom-1710000020.sql"]


def test_restore_dbs_test_main_top_level_failure_dispatches_notification(monkeypatch) -> None:
    settings = _restore_db_test_settings()
    observed: dict[str, object] = {}

    monkeypatch.setattr("scripts.restore_dbs_test.main.get_restore_db_test_settings", lambda: settings)
    monkeypatch.setattr("scripts.restore_dbs_test.main.setup_logging", lambda *_: None)
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main.build_restore_db_map",
        lambda *_: (_ for _ in ()).throw(RuntimeError("bootstrap boom")),
    )
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main._dispatch_notifications",
        lambda **kwargs: observed.update(kwargs),
    )

    exit_code = restore_dbs_test_main.main()

    assert exit_code == 1
    assert observed["success"] is False
    assert observed["title"] == "DB Restore Verification Failed"


def test_restore_dbs_test_main_attempts_teardown_after_failure(monkeypatch) -> None:
    settings = _restore_db_test_settings()
    run_dir = Path(settings.restore_temp_dir) / "1715660000-deadbeef"
    observed = {"called": 0, "temp_dir": None}

    monkeypatch.setattr("scripts.restore_dbs_test.main.get_restore_db_test_settings", lambda: settings)
    monkeypatch.setattr("scripts.restore_dbs_test.main.setup_logging", lambda *_: None)
    monkeypatch.setattr("scripts.restore_dbs_test.main.create_restore_run_dir", lambda *_: run_dir)
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main.build_restore_db_map",
        lambda *_: {
            "vidwiz": {
                "filename": "vidwiz-custom",
                "s3_bucket": "my-bucket",
                "s3_prefix": "db/vidwiz",
                "test_query": "SELECT 1",
                "expected_output": "1",
            }
        },
    )

    class FakeSession:
        def client(self, _name: str):
            return object()

    monkeypatch.setattr("scripts.restore_dbs_test.main.boto3.Session", lambda **_: FakeSession())
    monkeypatch.setattr("scripts.restore_dbs_test.main.latest_key", lambda *_: "db/vidwiz/vidwiz-custom-1710000020.sql")
    monkeypatch.setattr("scripts.restore_dbs_test.main.download_backup", lambda *_: None)
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main.restore_db",
        lambda *_: (_ for _ in ()).throw(RuntimeError("restore failed")),
    )
    monkeypatch.setattr("scripts.restore_dbs_test.main.run_test_query", lambda *_: None)
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main._dispatch_notifications",
        lambda **_: None,
    )
    monkeypatch.setattr(
        "scripts.restore_dbs_test.main.teardown",
        lambda temp_dir, *_: (
            observed.__setitem__("called", observed["called"] + 1),
            observed.__setitem__("temp_dir", temp_dir),
        ),
    )

    exit_code = restore_dbs_test_main.main()

    assert exit_code == 1
    assert observed["called"] == 1
    assert observed["temp_dir"] == run_dir


def test_backup_gdrive_main_top_level_failure_dispatches_notification(monkeypatch) -> None:
    settings = _backup_gdrive_settings()
    observed: dict[str, object] = {}
    logging_calls: list[tuple[object, bool]] = []

    monkeypatch.setattr("scripts.backup_gdrive.main.get_backup_gdrive_settings", lambda: settings)
    monkeypatch.setattr(
        "scripts.backup_gdrive.main.setup_logging",
        lambda logging_settings=None, include_file=True: logging_calls.append(
            (logging_settings, include_file)
        ),
    )
    monkeypatch.setattr(
        "scripts.backup_gdrive.main.subprocess.run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("rclone missing")),
    )
    monkeypatch.setattr(
        "scripts.backup_gdrive.main._dispatch_notifications",
        lambda **kwargs: observed.update(kwargs),
    )

    exit_code = backup_gdrive_main.main()

    assert exit_code == 1
    assert observed["success"] is False
    assert observed["title"] == "GDrive Backup Failed"
    assert logging_calls == [(settings.logging_settings(), False), (None, False)]
