# API

## General

### HTTP Auth

Protected endpoints require:

- Header: `Authorization: Bearer <ADMIN_TOKEN>`

`GET /me/whereabouts` takes `WHEREABOUTS_TOKEN` instead.

If token is missing or invalid, response is:

```json
{
  "error": {
    "code": "unauthorized",
    "message": "..."
  }
}
```

### Common Response Behavior

- Success responses use endpoint-specific models.
- Application failures use:

```json
{
  "error": {
    "code": "...",
    "message": "..."
  }
}
```

### Runtime Flow (Shared)

```text
Client Request
    |
    v
FastAPI Router
    |
    +--> (If protected) Token validation
    |
    v
Service Layer
    |
    +--> AppError? ----yes----> JSON error response
    |                          {"error": {"code", "message"}}
    |
    no
    v
JSON success response
```

## Endpoints

### `GET /health`

Short description:
Returns cached API runtime and integration availability.

ASCII flow:

```text
Client
  -> /health
  -> return cached state when TTL is valid
  -> otherwise check runtime dependencies and cache the result
```

Expected input:

- No auth required
- No request body

Expected output:

```json
{
  "status": "healthy",
  "checks": {
    "location_database": "available",
    "geofence_mapping": "available",
    "email": "available",
    "whatsapp": "available"
  }
}
```

Remarks:

- `status` is `healthy` when every required or enabled check is available;
  otherwise it is `degraded`.
- Each check is `available`, `unavailable`, or `disabled`. Disabled optional
  notification channels do not degrade the overall status.
- Email uses a bounded TCP connectivity probe. WhatsApp opens its configured
  Unix socket with a three-second timeout and closes it without sending a
  request. Neither probe sends a notification.
- WhatsApp availability describes local socket reachability. It does not
  prove that the linked account is authenticated, connected to WhatsApp, or
  able to deliver a message. The probe follows `WHATSAPP_ENABLED`, even when
  family notifications are disabled with `GEOFENCE_WHATSAPP_ENABLED=False`.
- Responses always use HTTP `200`, including degraded states.
- Results are cached in memory per API process for
  `HEALTH_CACHE_TTL_SECONDS` (60 seconds by default). Healthy and degraded
  responses use the same TTL, and concurrent refresh requests share one probe
  run.
- The public response intentionally excludes paths, hostnames, credentials,
  and failure details. Detailed failures are written only to application logs.

### `POST /geofence/events`

Short description:
Accepts a geofence event payload and triggers geofence notification dispatch.

ASCII flow:

```text
Client
  -> /geofence/events
  -> auth check
  -> send_geofence_notification(area, event)
  -> success/failure response
```

Expected input:

Headers:

- `Authorization: Bearer <ADMIN_TOKEN>`

Body:

```json
{
  "area": "Home",
  "event": "entered"
}
```

- `event` allowed values: `entered`, `exited`

Expected output:

Success (`200`):

```json
{
  "success": true,
  "message": "..."
}
```

Failure (`500`):

```json
{
  "error": {
    "code": "notification_failed",
    "message": "..."
  }
}
```

Remarks:

- Notification service treats dispatch as success when at least one enabled channel succeeds.
- Email templates continue to format from `{area}` and `{event}`.
- WhatsApp geofence dispatch requires both `WHATSAPP_ENABLED` and
  `GEOFENCE_WHATSAPP_ENABLED`. Its recipient is `WHATSAPP_TARGET_FAMILY`.
  Disabling the family channel leaves personal MCP and script notifications
  controlled by `WHATSAPP_ENABLED`.
- WhatsApp geofence messages use event-specific config templates:
  `GEOFENCE_WHATSAPP_ENTERED_TEMPLATE` for `entered` and
  `GEOFENCE_WHATSAPP_EXITED_TEMPLATE` for `exited`.

### `GET /me/whereabouts`

Short description:
Returns the latest position as a place name. It never returns coordinates.

Expected input:

- `Authorization: Bearer <WHEREABOUTS_TOKEN>`. This token opens only this endpoint, and `ADMIN_TOKEN` doesn't open it.

Expected output (`200`):

```json
{
  "available": true,
  "place": "near Lalbagh, Bengaluru",
  "moving": false,
  "seen_at": "2026-03-14T07:04:00Z",
  "minutes_ago": 4
}
```

Remarks:

- `available` is `false`, and the other fields are `null`, when there is no position, the last one is over 60 minutes old, or the lookup fails.
- `place` is the name of a named place or geofence when the position is inside one. Otherwise it is `near` and the closest names from `PLACE_NAMES_PATH`.
- `place` is `out` inside a hidden place, and where no known place is near.
- `moving` is `true` when the last two positions are over 500 m apart and within 15 minutes. It is always `false` inside a named place or geofence, and when `place` is `out`.
- `seen_at` is the phone's `fix_time` or the time the API received the position, whichever is older.

### `POST /me/location`

Short description:
Stores a location ping and schedules geofence transition evaluation in the background.

ASCII flow:

```text
Client
  -> /me/location
  -> auth check
  -> save_location_ping(SQLite)
  -> enqueue run_geofence_engine(background)
  -> immediate success response

Background task:
  run_geofence_engine
    -> fetch latest 2 location points
    -> resolve previous/current geofence
    -> detect transitions (entered/exited)
    -> send notifications per transition
```

Expected input:

Headers:

- `Authorization: Bearer <ADMIN_TOKEN>`

Body:

```json
{
  "latitude": 12.9716,
  "longitude": 77.5946,
  "fix_time": "2026-3-14 12:34:00"
}
```

Validation constraints:

- `latitude`: `-90` to `90`
- `longitude`: `-180` to `180`
- `fix_time`: optional. When the phone measured this position. The API accepts:
  - epoch seconds (10 digits) or milliseconds (13 digits)
  - India time as year, month, day, hour, minute and second, such as
    `2026-3-14 12:34:00`. Leading zeros and the separators don't matter.

  The API ignores a value it can't read and still stores the position.

Expected output:

Success (`200`):

```json
{
  "success": true,
  "id": 123,
  "timestamp": "2026-03-14T07:04:00+00:00"
}
```

Validation failure (`422`):

- Standard FastAPI validation error payload.

Persistence failure (`500`):

```json
{
  "error": {
    "code": "location_persist_failed",
    "message": "Failed to persist location ping"
  }
}
```

Remarks:

- Endpoint response is immediate; geofence evaluation happens asynchronously.
- Geofence engine needs at least two stored location points to evaluate transitions.
