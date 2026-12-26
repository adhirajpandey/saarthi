"""Database backup CLI."""

import datetime
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TypedDict
from urllib.parse import unquote, unquote_to_bytes

import boto3

from shared.logging import setup_logging
from shared.notifications.notify import notify
from shared.settings import BackupDbSettings, get_backup_db_settings

logger = logging.getLogger(__name__)

# All that pg_dump needs from the job, whose environment also holds other secrets.
PG_DUMP_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ")
DUMP_END = b"-- PostgreSQL database dump complete"
# Left beside the dumps after a failed run, so the next good run can say it recovered.
FAILED_RUN_MARKER = ".last-run-failed"


class DbBackupTarget(TypedDict):
    url: str
    filename: str
    s3_bucket: str
    s3_prefix: str
    schemas: tuple[str, ...]
    # Extensions the schemas depend on. A schema-limited dump leaves them out
    # unless named, and the dump would then fail to restore.
    extensions: tuple[str, ...]


def build_db_map(settings: BackupDbSettings) -> dict[str, DbBackupTarget]:
    return {
        "vidwiz": {
            "url": settings.vidwiz_db_url,
            "filename": settings.vidwiz_dump_filename,
            "s3_bucket": settings.backup_bucket,
            "s3_prefix": settings.vidwiz_s3_prefix,
            "schemas": ("public",),
            # Trigram indexes back VidWiz's fuzzy search, and vector columns
            # store its embeddings.
            "extensions": ("pg_trgm", "vector"),
        },
        "trackcrow": {
            "url": settings.trackcrow_db_url,
            "filename": settings.trackcrow_dump_filename,
            "s3_bucket": settings.backup_bucket,
            "s3_prefix": settings.trackcrow_s3_prefix,
            "schemas": ("public",),
            "extensions": (),
        },
        "smashdiary": {
            "url": settings.smashdiary_db_url,
            "filename": settings.smashdiary_dump_filename,
            "s3_bucket": settings.backup_bucket,
            "s3_prefix": settings.smashdiary_s3_prefix,
            # Drizzle records the applied migrations in its own schema.
            "schemas": ("public", "drizzle"),
            "extensions": (),
        },
    }


def split_db_password(db_url: str) -> tuple[str, str | None]:
    """Return the URL without its password, and the decoded password.

    Follows libpq's URL rules, where the user info ends at the first "@" and may
    contain "?" or "#". Errors never quote the URL.
    """
    scheme, separator, rest = db_url.partition("://")
    if not separator or scheme not in ("postgres", "postgresql"):
        raise ValueError("Database URL must start with postgres:// or postgresql://")

    password: str | None = None
    user_info, at_sign, location = rest.partition("@")
    if at_sign:
        user, colon, encoded_password = user_info.partition(":")
        if colon:
            password = encoded_password
    else:
        user, location = "", rest
    # A second "@", or a "/" before the first, means part of an unencoded
    # password would be read as the host.
    if "@" in location or "/" in user_info and at_sign:
        raise ValueError("Database URL needs its special characters percent-encoded")

    base, question_mark, query = location.partition("?")
    options = []
    for option in query.split("&") if question_mark else []:
        key, _, value = option.partition("=")
        # libpq ignores spaces around the key.
        key = unquote(key).strip()
        if key == "password":
            password = value
        elif key == "sslpassword":
            raise ValueError("Database URL must not contain sslpassword")
        else:
            options.append(option)

    safe_url = f"{scheme}://{user}{at_sign}{base}"
    if options:
        safe_url += "?" + "&".join(options)
    if password is not None:
        password = os.fsdecode(unquote_to_bytes(password))
    return safe_url, password


def prepare_dump_dir(dump_dir: Path) -> None:
    dump_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dump_dir.chmod(0o700)


def create_temp_dump(dump_dir: Path, filename: str) -> Path:
    """Create an empty owner-only file beside the dump it will replace."""
    descriptor, path = tempfile.mkstemp(prefix=f".{filename}-", suffix=".tmp", dir=dump_dir)
    os.close(descriptor)
    return Path(path)


def run_pg_dump(
    out_file: Path,
    db_url: str,
    extensions: tuple[str, ...] = (),
    schemas: tuple[str, ...] = ("public",),
) -> None:
    safe_url, password = split_db_password(db_url)
    env = {name: os.environ[name] for name in PG_DUMP_ENV if name in os.environ}
    if password is not None:
        env["PGPASSWORD"] = password
    cmd = [
        "pg_dump",
        f"--dbname={safe_url}",
        "--no-password",
        *(f"--schema={schema}" for schema in schemas),
        *(f"--extension={extension}" for extension in extensions),
        "--no-owner",
        "--no-privileges",
        f"--file={out_file}",
    ]
    logger.info("Running pg_dump for %s", out_file)
    completed = subprocess.run(
        cmd, check=False, env=env, stderr=subprocess.PIPE, text=True, errors="replace"
    )
    if completed.stderr:
        stderr = completed.stderr.strip()
        if password:
            stderr = stderr.replace(password, "[redacted]")
        logger.warning("pg_dump output: %s", stderr)
    if completed.returncode != 0:
        raise RuntimeError(f"pg_dump failed with exit code {completed.returncode}")


def sanity_check(dump_file: Path) -> None:
    if not dump_file.exists() or dump_file.stat().st_size == 0:
        raise RuntimeError(f"Dump failed: {dump_file} missing or empty")
    # pg_dump writes this last, so a dump without it was cut short.
    with dump_file.open("rb") as file:
        file.seek(max(0, dump_file.stat().st_size - 1024))
        if DUMP_END not in file.read():
            raise RuntimeError(f"Dump failed: {dump_file} is incomplete")

    logger.info("Sanity check passed for %s", dump_file)


def upload_to_s3(
    local_file: Path,
    bucket: str,
    prefix: str,
    settings: BackupDbSettings,
) -> None:
    session = boto3.Session(
        aws_access_key_id=settings.aws_access_key,
        aws_secret_access_key=settings.aws_secret_access_key,
    )
    s3 = session.client("s3")

    ts = int(datetime.datetime.now().timestamp())
    key = f"{prefix}/{local_file.stem}-{ts}.sql"
    logger.info("Uploading %s to s3://%s/%s", local_file, bucket, key)
    s3.upload_file(str(local_file), bucket, key)


def teardown(files_to_cleanup: list[Path]) -> None:
    """Remove any dump files created during execution."""
    for file_path in files_to_cleanup:
        try:
            if file_path.exists():
                file_path.unlink()
                logger.info("Cleaned up temporary file %s", file_path)
        except Exception as exc:
            logger.warning("Failed to clean up %s: %s", file_path, exc)


def _build_whatsapp_summary(title: str, output_lines: list[str], success: bool) -> str:
    relevant_lines = [
        line for line in output_lines if "Backup failed" in line or "Backup complete" in line
    ]
    if not relevant_lines:
        relevant_lines = output_lines[-5:]
    status = "SUCCESS" if success else "FAILED"
    return "\n".join([f"{title} ({status})", *relevant_lines[:8]])


def _dispatch_notifications(
    settings: BackupDbSettings,
    title: str,
    output_lines: list[str],
    success: bool,
) -> bool:
    """Send the summary. Return False if it still has to reach someone."""
    if not settings.whatsapp_enabled:
        logger.info("WhatsApp notifications are disabled; skipping backup notification")
        return True
    try:
        summary = _build_whatsapp_summary(title, output_lines, success)
        return notify(summary, settings.notification_settings()).accepted
    except Exception as exc:
        logger.error("Failed to dispatch backup notification: %s", exc)
        return False


def _mark_failed_run(dump_dir: Path) -> None:
    try:
        (dump_dir / FAILED_RUN_MARKER).touch()
    except OSError as exc:
        logger.warning("Could not note the failed run: %s", exc)


def main() -> int:
    settings: BackupDbSettings | None = None
    output_lines: list[str] = []
    try:
        settings = get_backup_db_settings()
        setup_logging(settings.logging_settings(), include_file=False)
        db_map = build_db_map(settings)
        dump_dir = Path(settings.db_dump_dir)
        prepare_dump_dir(dump_dir)

        created_files: list[Path] = []
        success = True

        try:
            for db_name, db_conf in db_map.items():
                msg = f"\n=== Processing DB: {db_name} ==="
                logger.info(msg.strip())
                output_lines.append(msg)

                dump_path = dump_dir / f"{db_conf['filename']}.sql"
                try:
                    temp_path = create_temp_dump(dump_dir, db_conf["filename"])
                    created_files.append(temp_path)
                    run_pg_dump(
                        temp_path, db_conf["url"], db_conf["extensions"], db_conf["schemas"]
                    )
                    output_lines.append("Running pg_dump command...")

                    sanity_check(temp_path)
                    output_lines.append("Sanity check passed")

                    # Before the upload, so a failed upload still leaves the new dump here.
                    temp_path.replace(dump_path)
                    logger.info("Kept newest dump at %s", dump_path)

                    try:
                        upload_to_s3(
                            local_file=dump_path,
                            bucket=db_conf["s3_bucket"],
                            prefix=db_conf["s3_prefix"],
                            settings=settings,
                        )
                    except Exception as exc:
                        raise RuntimeError(
                            f"upload failed, new dump kept on disk: {exc}"
                        ) from exc
                    output_lines.append(
                        f"Uploading to s3://{db_conf['s3_bucket']}/{db_conf['s3_prefix']}/..."
                    )

                    msg = f"Backup complete for {db_name}"
                    logger.info(msg)
                    output_lines.append(msg)
                except Exception as exc:
                    success = False
                    msg = f"Backup failed for {db_name}: {exc}"
                    logger.error(msg)
                    output_lines.append(msg)
        finally:
            logger.info("=== Teardown ===")
            output_lines.append("\n=== Teardown ===")
            teardown(created_files)

        marker = dump_dir / FAILED_RUN_MARKER
        if not success:
            _mark_failed_run(dump_dir)
            _dispatch_notifications(
                settings=settings,
                title="DB Backup Failed",
                output_lines=output_lines,
                success=False,
            )
            return 1

        logger.info("All backups completed successfully")
        # A routine success is quiet. The first one after a failure isn't.
        if marker.exists() and _dispatch_notifications(
            settings=settings,
            title="DB Backup Recovered",
            output_lines=output_lines,
            success=True,
        ):
            try:
                marker.unlink(missing_ok=True)
            except OSError as exc:
                # The backups are fine. At worst the next run repeats this message.
                logger.warning("Could not clear the failed-run marker: %s", exc)
        return 0
    except Exception as exc:
        setup_logging(include_file=False)
        error_msg = f"Backup failed: {exc}"
        logger.exception(error_msg)
        if settings is not None:
            _mark_failed_run(Path(settings.db_dump_dir))
            _dispatch_notifications(
                settings=settings,
                title="DB Backup Failed",
                output_lines=[error_msg, *output_lines],
                success=False,
            )
        return 1


if __name__ == "__main__":
    sys.exit(main())
