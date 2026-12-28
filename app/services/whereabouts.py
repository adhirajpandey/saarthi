"""Latest position as a place name, for callers that must never see coordinates."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import logging
import re
from pathlib import Path
from typing import Any

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict

from app.services.geofence_engine import GeofenceArea, _haversine_meters, resolve_geofence
from app.services.location import LocationRecord, get_latest_location_records
from app.utils.timezone import IST
from shared.settings import ApiSettings

logger = logging.getLogger(__name__)

# What he gets for a hidden place and for a place nobody has named. The two must look the same.
OUT = "out"
TOO_OLD = timedelta(minutes=60)
# Two positions this far apart, this close in time, mean he's travelling.
MOVING_METERS = 500
MOVING_WITHIN = timedelta(minutes=15)
# How far a place's name still describes a position.
LOCALITY_METERS = 3_000
TOWN_METERS = 15_000
CITY_METERS = 30_000


class PrivatePlaces(BaseModel):
    model_config = ConfigDict(extra="forbid")

    named: list[GeofenceArea]
    hidden: list[GeofenceArea]


@dataclass(slots=True)
class Whereabouts:
    place: str
    moving: bool
    seen_at: datetime
    minutes_ago: int


def parse_fix_time(value: Any) -> datetime | None:
    """Read the phone's own time for a position: seconds, milliseconds, or local "Y-M-D H:M:S"."""
    try:
        text = str(value).strip()
        if re.fullmatch(r"\d{10}(\d{3})?", text):
            return datetime.fromtimestamp(int(text[:10]), UTC)
        parts = re.fullmatch(r"(\d{4})\D+(\d\d?)\D+(\d\d?)\D+(\d\d?)\D+(\d\d?)\D+(\d\d?)", text)
        return datetime(*map(int, parts.groups()), tzinfo=IST).astimezone(UTC) if parts else None
    except (ValueError, OverflowError):
        return None


def _seen_at(point: LocationRecord) -> datetime:
    """The older of the phone's time and ours, since a phone can resend an old position."""
    return min(point.timestamp, point.fixed_at) if point.fixed_at else point.timestamp


def _distance(point: LocationRecord, latitude: float, longitude: float) -> float:
    return _haversine_meters(point.latitude, point.longitude, latitude, longitude)


def _area_name(point: LocationRecord, path: str) -> str:
    """Nearest neighbourhood and city. Reads the file each time, so it never sits in memory."""
    locality: tuple[float, str] | None = None
    nearest: dict[str, tuple[float, str]] = {}
    with open(path, encoding="utf-8") as rows:
        for row in rows:
            english, local, kind, latitude, longitude = row.rstrip("\n").split("\t")
            # A third of a degree is over 30 km anywhere this list covers.
            if abs(float(latitude) - point.latitude) > 0.35 or abs(float(longitude) - point.longitude) > 0.35:
                continue
            name = next((n for n in (english, local) if re.fullmatch(r"[A-Za-z0-9][\w .,'()/&-]{1,49}", n)), None)
            if name is None:
                continue
            found = (_distance(point, float(latitude), float(longitude)), name)
            locality = min(locality, found) if locality else found
            nearest[kind] = min(nearest.get(kind, found), found)
    city, town = nearest.get("city"), nearest.get("town")
    names = [
        locality[1] if locality and locality[0] <= LOCALITY_METERS else None,
        city[1] if city and city[0] <= CITY_METERS else town[1] if town and town[0] <= TOWN_METERS else None,
    ]
    known = list(dict.fromkeys(name for name in names if name))
    return "near " + ", ".join(known) if known else OUT


def _describe(
    points: list[LocationRecord], mapping: list[GeofenceArea], settings: ApiSettings
) -> tuple[str, bool]:
    current = points[0]
    private = PrivatePlaces.model_validate(json.loads(Path(settings.private_places_path).read_text("utf-8")))
    if resolve_geofence(current, private.hidden):
        return OUT, False
    if known := resolve_geofence(current, private.named + mapping):
        return known.name, False
    place = _area_name(current, settings.place_names_path)
    if place == OUT or len(points) < 2:
        return place, False
    before = points[1]
    apart = _distance(current, before.latitude, before.longitude)
    return place, apart > MOVING_METERS and _seen_at(current) - _seen_at(before) <= MOVING_WITHIN


async def find_whereabouts(settings: ApiSettings, mapping: list[GeofenceArea]) -> Whereabouts | None:
    """Return the latest place, or None when it's too old, missing or can't be worked out."""
    try:
        points = await get_latest_location_records(settings.location_db_path, limit=2)
        if not points:
            return None
        seen_at = _seen_at(points[0])
        age = max(datetime.now(UTC) - seen_at, timedelta())
        if age > TOO_OLD:
            return None
        place, moving = await run_in_threadpool(_describe, points, mapping, settings)
    except Exception as exc:
        # Only the kind of error. Its text can quote coordinates from the places file.
        logger.error("Whereabouts lookup failed: %s", type(exc).__name__)
        return None
    return Whereabouts(place, moving, seen_at, int(age.total_seconds() // 60))
