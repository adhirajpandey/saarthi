"""API request and response schemas."""

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


HealthStatus = Literal["healthy", "degraded"]
HealthCheckState = Literal["available", "unavailable", "disabled"]


class HealthChecks(BaseModel):
    location_database: HealthCheckState
    geofence_mapping: HealthCheckState
    email: HealthCheckState
    whatsapp: HealthCheckState


class HealthCheckResponse(BaseModel):
    status: HealthStatus
    checks: HealthChecks


class GeofenceEvent(StrEnum):
    ENTERED = "entered"
    EXITED = "exited"


class GeofenceEventRequest(BaseModel):
    area: str
    event: GeofenceEvent


class GeofenceEventResponse(BaseModel):
    success: bool
    message: str


class MeLocationRequest(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    # When the phone measured this position. Accepted in any shape, so a bad value never costs a ping.
    fix_time: Any = None


class MeLocationResponse(BaseModel):
    success: bool
    id: int
    timestamp: datetime


class WhereaboutsResponse(BaseModel):
    """A place name and its age. Never coordinates."""

    available: bool
    place: str | None = None
    moving: bool | None = None
    seen_at: datetime | None = None
    minutes_ago: int | None = None


class RecordingReceipt(BaseModel):
    filename: str
    sha256: str
