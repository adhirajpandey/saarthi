"""Example repository-managed runtime configuration.

Copy this file to `app/config/config.py` and adjust non-sensitive operational values.
Keep secrets and URL/DB connection values in `.env`.
"""

APP_CONFIG = {
    "APP_NAME": "SAARTHI",
    "LOCATION_DB_PATH": "data/saarthi.db",
    "GEOFENCE_MAPPING_PATH": "data/geofence_mapping.json",
    # Places only GET /me/whereabouts knows: {"named": [...], "hidden": [...]}, each in the
    # shape of a geofence. A named place never triggers a message. A hidden one shows as "out".
    "PRIVATE_PLACES_PATH": "data/private_places.json",
    # Tab-separated OpenStreetMap places: English name, name, kind, latitude, longitude.
    "PLACE_NAMES_PATH": "data/place_names.tsv",
    "HEALTH_CACHE_TTL_SECONDS": 60,
}

LOGGING_CONFIG = {
    "LOG_LEVEL": "INFO",
    "LOG_FORMAT": "%(asctime)s - %(name)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s",
    "LOG_DATE_FORMAT": "%Y-%m-%d %H:%M:%S",
    "LOG_FILE": "logs/app.log",
}

NOTIFICATION_FLAGS = {
    "EMAIL_ENABLED": True,
    "WHATSAPP_ENABLED": False,
    # Gets a personal message when WhatsApp fails. Required when both flags are True.
    "NOTIFICATION_EMAIL_RECIPIENT": None,
}

WHATSAPP_CONFIG = {
    "WHATSAPP_SOCKET_PATH": "/srv/appdata/wacli/store/.send.sock",
    "WHATSAPP_TARGET_FAMILY": None,
    "WHATSAPP_TARGET_PERSONAL": None,
    "WHATSAPP_TIMEOUT_SECONDS": 60,
}

GEOFENCE_CONFIG = {
    "GEOFENCE_WHATSAPP_ENABLED": True,
    "GEOFENCE_SUBJECT_TEMPLATE": "Parivaar Location Update: {area}",
    "GEOFENCE_EMAIL_TEMPLATE": "Namaste,\n\nAdhiraj ne {area} area me {event} kiya hai.\n\nDhanyavaad,\nSaarthi",
    "GEOFENCE_WHATSAPP_ENTERED_TEMPLATE": "Location update: Adhiraj {area} me aa gaye hain.",
    "GEOFENCE_WHATSAPP_EXITED_TEMPLATE": "Location update: Adhiraj {area} se nikal gaye hain.",
    "GEOFENCE_UPDATES_RECIPIENT": "alerts@example.com",
    "GEOFENCE_SENDER_NAME": "Saarthi",
}

BACKUP_DB_CONFIG = {
    "BACKUP_BUCKET": "backups",
    "VIDWIZ_S3_PREFIX": "db/vidwiz",
    "TRACKCROW_S3_PREFIX": "db/trackcrow",
    "SMASHDIARY_S3_PREFIX": "db/smashdiary",
    "VIDWIZ_DUMP_FILENAME": "vidwiz_backup",
    "TRACKCROW_DUMP_FILENAME": "trackcrow_backup",
    "SMASHDIARY_DUMP_FILENAME": "smashdiary_backup",
    # Keeps the newest good dump of each database. The job sets it to mode 0700.
    "DB_DUMP_DIR": "data/db-dumps",
}

RESTORE_DB_TEST_CONFIG = {
    "RESTORE_PG_IMAGE": "pgvector/pgvector:pg17",
    "RESTORE_TIMEOUT_SECONDS": 60,
    "RESTORE_TEMP_DIR": "data/restore-db-tests",
    "VIDWIZ_RESTORE_TEST_QUERY": "SELECT * FROM videos WHERE video_id = 'RU7M2RwW42U'",
    "VIDWIZ_RESTORE_EXPECTED_OUTPUT": "I Let My Viewers Try to Hack Me",
    "TRACKCROW_RESTORE_TEST_QUERY": (
        'SELECT * FROM "Transaction" WHERE uuid = '
        "'00049fa6-9673-446c-b961-2146b9ac0c61'"
    ),
    "TRACKCROW_RESTORE_EXPECTED_OUTPUT": "Push Medical Store",
    "SMASHDIARY_RESTORE_TEST_QUERY": "SELECT 1",
    "SMASHDIARY_RESTORE_EXPECTED_OUTPUT": "1",
}

GDRIVE_CONFIG = {
    "GDRIVE_SOURCE": "personal-drive",
    "GDRIVE_DESTINATION": "dwaar-s3:dwaar/backups/gdrive",
    "GDRIVE_FOLDERS": ["home", "workspace"],
}

SHIKARI_CONFIG = {
    "SHIKARI_DB_PATH": "data/shikari/rides.db",
    "SHIKARI_SESSIONS_PATH": "data/shikari/sessions",
    "SHIKARI_OUTPUTS_PATH": "data/shikari/outputs",
    "SHIKARI_DEFAULT_THEME": "dark",
    "SHIKARI_DEFAULT_OUTPUT_FORMAT": "png",
}

CONFIG = {
    **APP_CONFIG,
    **LOGGING_CONFIG,
    **NOTIFICATION_FLAGS,
    **WHATSAPP_CONFIG,
    **GEOFENCE_CONFIG,
    **BACKUP_DB_CONFIG,
    **RESTORE_DB_TEST_CONFIG,
    **GDRIVE_CONFIG,
    **SHIKARI_CONFIG,
}
