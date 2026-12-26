# Scripts

## General

### Entry Points

Scripts are exposed via `pyproject.toml`:

- `backup-dbs` -> `scripts.backup_dbs.main:main`
- `backup-gdrive` -> `scripts.backup_gdrive.main:main`
- `cloudflare-zones` -> `scripts.cloudflare_zones.main:main`
- `cloudflare-dns` -> `scripts.cloudflare_dns.main:main`
- `google-tasks-auth` -> `scripts.google_tasks_auth.main:main`
- `restore-dbs-test` -> `scripts.restore_dbs_test.main:main`
- `shikari-visualize` -> `scripts.shikari_visualize.main:main`

Remarks:

- MCP is served by `mcp-server/server.py`; it is not a `pyproject.toml` script entry point.
- Recording messages use `python -m scripts.transcribe_recordings.alerts`.

### Shared Runtime Behavior

- Scripts load typed settings from `shared/settings.py`.
- Logging is initialized via `shared.logging.setup_logging(...)`.
- `backup-dbs` and `backup-gdrive` emit logs to the console only. Host cron
  redirects their complete stdout and stderr to separate per-job log files.
- Other runtimes continue using the configured console and file handlers.
- Exit code convention:
  - `0` = success
  - `1` = failure

### Shared Notification Pattern

Backup and restore-verification scripts optionally send status notifications
through WhatsApp. `backup-dbs` sends one only when a run fails, and once when
the next run succeeds. When `WHATSAPP_ENABLED` is `True`, their settings require the
`WHATSAPP_SOCKET_PATH`, `WHATSAPP_TARGET_PERSONAL`, and a
`WHATSAPP_TIMEOUT_SECONDS` value greater than five. The default timeout is
60 seconds. When disabled, the jobs continue without sending a summary.

All three workflows send through the existing wacli sync process's Unix
socket. `GEOFENCE_WHATSAPP_ENABLED` does not control script notifications.
Notification failure does not change the backup or restore exit code.
Acceptance by WhatsApp counts as success even if wacli cannot store local
history. The sender does not automatically retry an unconfirmed send.

If WhatsApp refuses or doesn't confirm a message and `EMAIL_ENABLED` is
`True`, the message goes by email to `NOTIFICATION_EMAIL_RECIPIENT` instead.
Settings then also require that recipient and the `SMTP_*` values. After an
ambiguous timeout the message can arrive on both channels.

The cron container mounts the wacli store read-only. Host-side
`restore-dbs-test` uses the host socket directly and needs a user with access
to that socket. Host configuration is described in
[Deployment](deployment.md#manual-database-restore-verification).

## Scripts

### Recording messages

Run the alert command after scheduled recording processing. The command uses
`TRANSCRIPTION_STATE_DIR` for the jobs database and persists deduplication in
`alerts.sqlite3` in the same directory. For summary account alerts, set
`TRANSCRIPTION_STATE_DIR` for the scheduled summary command too. The alert
runner and summary job both need write access to this state directory.

```bash
python -m scripts.transcribe_recordings.alerts \
  --transcription-exit 0 --summary-exit 0 --sync-stale 0 --watch-incomplete 0
```

Pass the actual exit status for each job that ran and omit the flag if it
didn't run. Three consecutive failures trigger a processing alert. A success
resets the count and exit status `75` leaves it in place. For sync checks, pass
`1` for a current issue, `0` after recovery, or omit the flag to keep the last
observation. A monthly budget hold can alert once per calendar month. Credit
exhaustion, unreadable audio, terminal transcription errors and a blocked
summary account can alert as soon as the worker observes them. Successful
jobs, usable alternate keys, and prior failures from before alert tracking
started stay quiet.

The command reads the shared notification settings from `app/config/config.py`,
and only the `SMTP_*` values from the environment. It accepts a direct personal
contact JID. Mount the wacli store directory read-only so the command can
connect to the existing socket. Problem alerts use fixed text. All messages go
to the configured private chat, or to `NOTIFICATION_EMAIL_RECIPIENT` if
WhatsApp fails.

`--dry-run` previews a message without changing alert state or opening the
socket. The command exits `0` for a quiet run, successful delivery, or
disabled notifications, and `1` for invalid configuration, state errors,
or failed delivery.

`alerts.sqlite3` keeps one status for each active problem, with the channel
that accepted it. A problem that clears is forgotten, so it can alert again.

| Status | Meaning | Next run, while the problem lasts |
| --- | --- | --- |
| `accepted` | WhatsApp or email took the message | Stays quiet |
| `failed` | Neither took it, and WhatsApp certainly didn't send it | Tries WhatsApp, then email |
| `unknown` | WhatsApp may have sent it, and email didn't | Tries email only, so WhatsApp can't show it twice |

An alert is saved as `unknown` before each send, in case the job dies during
it. Alerts attempted by a version without statuses are also `unknown`, so any
that are still active go out by email once.

Set `TRANSCRIPTS_DIR` to announce recordings that are ready. This happens only
when `--summary-exit` is passed, after the index has been refreshed. One message
lists every new recording with its start time, length, source and summary title,
up to ten. The first run notes existing recordings without announcing them.
Each recording is announced once, tracked by content, so renaming a file stays
quiet. If neither channel sent the message, the next run announces it again. An
unconfirmed one isn't repeated. If its summary failed, the message says so and
no second message follows.
Pass `--summaries-waiting` when another summary pass is due straight away, so
recordings without a summary wait for it.

### `backup-dbs`

Short description:
Backs up configured PostgreSQL databases to S3 and reports failures.

ASCII flow:

```text
Load BackupDbSettings
  -> build db map
  -> for each DB:
       pg_dump
       sanity check (non-empty + complete)
       replace the newest dump in DB_DUMP_DIR
       upload to S3
  -> teardown temporary files
  -> after a failure, or the first success after one: send a summary
  -> exit 0 or 1
```

Expected input:

Configuration (`app/config/config.py`):

- `BACKUP_BUCKET`
- `VIDWIZ_S3_PREFIX`
- `TRACKCROW_S3_PREFIX`
- `SMASHDIARY_S3_PREFIX`
- `VIDWIZ_DUMP_FILENAME`
- `TRACKCROW_DUMP_FILENAME`
- `SMASHDIARY_DUMP_FILENAME`
- `DB_DUMP_DIR`
- notification toggles and shared runtime values

Secrets / connections (`.env`):

- `AWS_ACCESS_KEY`
- `AWS_SECRET_ACCESS_KEY`
- `VIDWIZ_DB_URL`
- `TRACKCROW_DB_URL`
- `SMASHDIARY_DB_URL`

System prerequisites:

- `pg_dump` available on PATH.
- network access to DB + S3

Expected output:

- Exit code `0` when all DB backups complete.
- Exit code `1` when any DB backup step fails or setup fails.
- Log output emitted to stdout/stderr; the Docker cron deployment captures it
  in `logs/cron-backup-dbs.log` on the host.
- The newest good dump of each database stays in `DB_DUMP_DIR`. Temporary files
  are cleaned up in teardown.

Remarks:

- If one DB fails, script continues processing remaining targets, then returns failure overall.
- A routine success sends nothing. A failed run leaves `.last-run-failed` in
  `DB_DUMP_DIR`. The next good run sends one recovery message and removes the
  marker once WhatsApp or email accepts it.
- This job can't report that it never ran. Watch its schedule from outside.
- Dumps cover the `public` schema plus any extensions a target lists. VidWiz lists
  `pg_trgm`, whose trigram indexes would otherwise make its dump fail to restore.
- `pg_dump` failures report only the process exit code. Database connection
  URLs and subprocess arguments are excluded from logs and notifications.
- Top-level failures also attempt notification dispatch when settings are available.

### `backup-gdrive`

Short description:
Copies configured Google Drive folders to destination storage using `rclone`, then sends status notifications.

ASCII flow:

```text
Load BackupGdriveSettings
  -> for each configured folder:
       run rclone copy
       collect stdout/stderr/failures
  -> dispatch WhatsApp summary
  -> exit 0 or 1
```

Expected input:

Configuration (`app/config/config.py`):

- `GDRIVE_SOURCE`
- `GDRIVE_DESTINATION`
- `GDRIVE_FOLDERS`
- notification toggles and shared runtime values

System prerequisites:

- `rclone` installed and configured for referenced remotes. In Docker
  deployment, set `SAARTHI_RCLONE_CONFIG_PATH`. If the config references a
  service account file, also set `SAARTHI_RCLONE_SERVICE_ACCOUNT_PATH`. The
  container mounts those files under `/app/secrets/rclone/`.
- network access to source/destination

Expected output:

- Exit code `0` when all folder copies succeed.
- Exit code `1` when any folder copy fails or setup fails.
- Aggregated command output captured for notifications.
- Log output emitted to stdout/stderr; the Docker cron deployment captures it
  in `logs/cron-backup-gdrive.log` on the host.

Remarks:

- Script processes all folders and computes final success at the end.
- WhatsApp summary is intentionally concise compared to full command output.

### `restore-dbs-test`

Short description:
Verifies the latest S3 database backups by restoring them into disposable PostgreSQL containers and running configured test queries.

Run this command manually from the Docker host when restoreability needs to be
checked, such as after changing backup configuration or as part of a periodic
disaster-recovery check. It is not a scheduled backup job and must not be run
inside `saarthi-cron`: the script invokes the host's Docker CLI to create and
remove its own disposable PostgreSQL containers, while the ops container does
not mount the Docker socket.

ASCII flow:

```text
Load RestoreDbTestSettings
  -> build restore target map
  -> create per-run temp workspace under RESTORE_TEMP_DIR
  -> for each DB:
       locate latest S3 backup key
       download dump into run workspace
       start disposable Postgres container
       restore dump
       run verification query
  -> teardown run workspace + containers
  -> dispatch WhatsApp summary
  -> exit 0 or 1
```

Expected input:

Configuration (`app/config/config.py`):

- `BACKUP_BUCKET`
- `VIDWIZ_S3_PREFIX`
- `TRACKCROW_S3_PREFIX`
- `SMASHDIARY_S3_PREFIX`
- `VIDWIZ_DUMP_FILENAME`
- `TRACKCROW_DUMP_FILENAME`
- `SMASHDIARY_DUMP_FILENAME`
- `RESTORE_PG_IMAGE`
- `RESTORE_TIMEOUT_SECONDS`
- `RESTORE_TEMP_DIR`
- `VIDWIZ_RESTORE_TEST_QUERY`
- `VIDWIZ_RESTORE_EXPECTED_OUTPUT`
- `TRACKCROW_RESTORE_TEST_QUERY`
- `TRACKCROW_RESTORE_EXPECTED_OUTPUT`
- `SMASHDIARY_RESTORE_TEST_QUERY`
- `SMASHDIARY_RESTORE_EXPECTED_OUTPUT`
- notification toggles and shared runtime values

Secrets / connections (`.env`):

- `AWS_ACCESS_KEY`
- `AWS_SECRET_ACCESS_KEY`
- `RESTORE_PG_PASSWORD`

System prerequisites:

- run from the Saarthi repository checkout on the Docker host
- project dependencies installed with `uv sync`
- configured `app/config/config.py` and `.env` files
- Docker available on PATH
- permission for the current host user to run Docker commands
- access to the configured PostgreSQL image in `RESTORE_PG_IMAGE`
- network access to S3

Manual invocation:

```bash
cd /home/adhiraj/projects/saarthi
uv run restore-dbs-test
```

Expected output:

- Exit code `0` when all restore verification checks pass.
- Exit code `1` when any restore step, verification query, or setup step fails.
- Log output written to configured log destination.
- Temporary restore artifacts and disposable containers are cleaned up in teardown.

Remarks:

- If one DB fails, the script continues processing remaining targets, then returns failure overall.
- A successful run logs `Restore verification passed` for every configured
  database, logs `All restore verification checks passed`, and exits with code
  `0`. Any missing backup, restore error, or query mismatch exits with code `1`.
- Restore SQL runs with `ON_ERROR_STOP`, so any statement error fails that
  target instead of allowing a later verification query to mask a partial
  restore. Keep `RESTORE_PG_IMAGE` compatible with the `pg_dump` client used
  to create the backup.
- The restore password is passed to the Docker client through its environment;
  the secret value is not included in the `docker run` argument list.
- Readiness waits until the image entrypoint hands PID 1 to the final
  PostgreSQL server, avoiding the temporary server used during image
  initialization.
- `RESTORE_TEMP_DIR` is a parent workspace, not the directory deleted directly.
- Each run creates its own disposable child directory under `RESTORE_TEMP_DIR` and teardown removes only that run directory.
- Disposable containers are named `restore-test-vidwiz`,
  `restore-test-trackcrow`, and `restore-test-smashdiary`. Teardown attempts to
  remove them and the per-run workspace whether verification passes or fails.
- If a run is interrupted before teardown finishes, inspect leftovers with
  `docker ps -a --filter name=restore-test-` before rerunning. A new run removes
  a same-named restore container before recreating it.
- Top-level failures also attempt notification dispatch when settings are available.

### `cloudflare-zones`

Short description:
Lists Cloudflare zones visible to the configured API token.

ASCII flow:

```text
Load CloudflareSettings
  -> validate CLI filters
  -> call Cloudflare zones API
  -> normalize zone payloads
  -> print table or JSON
  -> exit 0 or 1
```

Expected input:

Secrets / auth (`.env`):

- `CLOUDFLARE_API_TOKEN`

CLI options:

- `list`
- `--name`
- `--status`
- `--page`
- `--per-page`
- `--json`

System prerequisites:

- network access to the Cloudflare API
- token with zone read access

Expected output:

- Exit code `0` when the zone query succeeds.
- Exit code `1` when validation, auth, network, or Cloudflare API calls fail.
- Human-readable zone summary by default.
- Structured JSON payload with `success`, `count`, `filters`, and `zones` when `--json` is passed.

Remarks:

- This script is read-only.
- Results are normalized before display; raw Cloudflare payloads are not printed by default.

### `cloudflare-dns`

Short description:
Lists or fetches DNS records from a Cloudflare zone using the configured API token.

ASCII flow:

```text
Load CloudflareSettings
  -> validate CLI filters
  -> resolve zone_name -> zone_id when needed
  -> call Cloudflare DNS records API
  -> normalize record payloads
  -> print table/detail or JSON
  -> exit 0 or 1
```

Expected input:

Secrets / auth (`.env`):

- `CLOUDFLARE_API_TOKEN`

CLI subcommands:

- `list --zone-id <id>` or `list --zone-name <name>`
- `get --zone-id <id> --record-id <id>`
- `get --zone-name <name> --record-id <id>`

Optional `list` filters:

- `--type`
- `--name`
- `--content`
- `--proxied`
- `--not-proxied`
- `--page`
- `--per-page`
- `--json`

Optional `get` flags:

- `--json`

System prerequisites:

- network access to the Cloudflare API
- token with DNS read access for the target zone

Expected output:

- Exit code `0` when the DNS query succeeds.
- Exit code `1` when validation, auth, network, or Cloudflare API calls fail.
- Human-readable record list or record detail by default.
- Structured JSON payload with `success`, `count`, `filters`, and `records` for `list --json`.
- Structured JSON payload with `success` and `record` for `get --json`.

Remarks:

- Exactly one of `--zone-id` or `--zone-name` is required per request.
- `--zone-name` is resolved to a zone ID before DNS record queries are made.
- This script is read-only.

### `google-tasks-auth`

Short description:
Authorizes Saarthi against a personal Google account for read-write Google
Tasks access (`tasks` scope) and writes authorized-user token JSON to the
configured token path.

ASCII flow:

```text
Load GoogleTasksSettings
  -> start Google OAuth Desktop app flow
  -> complete browser or headless pasted-redirect auth
  -> write token JSON to GOOGLE_TASKS_TOKEN_PATH
  -> exit 0 or 1
```

Expected input:

Secrets / auth (`.env`):

- `GOOGLE_TASKS_CLIENT_ID`
- `GOOGLE_TASKS_CLIENT_SECRET`
- `GOOGLE_TASKS_TOKEN_PATH`

CLI options:

- `--headless`

System prerequisites:

- network access to Google OAuth and Google Tasks endpoints
- a Google Cloud project with the Google Tasks API enabled
- an OAuth Desktop app client configured for the target Google account

Expected output:

- Exit code `0` when auth succeeds and the token file is written.
- Exit code `1` when validation, OAuth, network, or token-file writes fail.
- Success message with the written token path on stdout.

Remarks:

- Default mode opens a local browser callback flow.
- `--headless` prints a Google login URL, then prompts for the pasted redirect
  URL from another machine's browser.
- The written token file includes refresh token state and is reused by the
  Google Tasks MCP tools.

### `shikari-visualize`

Short description:
Generates Plotly dashboards from bike sensor session directories.

ASCII flow:

```text
Load ShikariSettings
  -> resolve session data path
  -> discover candidate sessions (requires meta/device.csv + >=1 sensor csv)
  -> load + normalize sensor/meta CSVs
  -> build combined dashboard figure
  -> write html/png/pdf outputs
  -> exit 0 or 1
```

Expected input:

Configuration (`app/config/config.py`):

- `SHIKARI_SESSIONS_PATH`
- `SHIKARI_OUTPUTS_PATH`
- `SHIKARI_DEFAULT_THEME`
- `SHIKARI_DEFAULT_OUTPUT_FORMAT`

CLI options:

- `session` (optional)
- `--list`
- `--data-dir` (override sessions path)
- `--output` (`png`, `html`, `pdf`)
- `--theme` (`light`, `dark`)

Runtime prerequisites:

- Python dependencies installed via `uv sync` (includes `plotly` + `kaleido`)

Expected output:

- Exit code `0` on success.
- Exit code `1` for invalid input paths, load failures, or render/export failures.
- Generated files in `SHIKARI_OUTPUTS_PATH` (default `data/shikari/outputs`).

Remarks:

- Data merge target is `data/shikari/sessions`.
- Early/partial sessions without `meta/device.csv` are excluded from candidates.
- `--data-dir` can be used to render from any alternate sessions directory.

### Historical Migration Notes

- Sessions were consolidated into the logical `data/shikari/sessions` path.
  In Habitat containers this resolves under `/app/data`, backed by the host
  directory `/srv/appdata/saarthi`.
- Legacy source used during the one-time migration: `/home/adhiraj/testing/shikari/sessions`.
- Generated artifacts use `data/shikari/outputs` inside the application. Local
  runs use the git-ignored `data/` directory unless an external path is
  configured; Habitat containers write to the `/srv/appdata/saarthi` bind
  mount.

## Run Commands

- Docker deployment and cron commands are documented in `deployment.md`.
- `uv run backup-dbs`
- `uv run backup-gdrive`
- `uv run cloudflare-zones list`
- `uv run cloudflare-dns list --zone-name adhirajpandey.tech --proxied`
- `uv run google-tasks-auth --headless`
- `uv run restore-dbs-test`
- `uv run shikari-visualize --list`
- `uv run shikari-visualize 2026-03-13-22:02:58 --output html png`
