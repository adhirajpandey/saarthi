"""Tests for the whereabouts lookup. Every place here is invented."""

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from app.services.location import initialize_location_db
from app.services.whereabouts import parse_fix_time

KEY = {"Authorization": "Bearer test-whereabouts-token-0123456789"}
ADMIN = {"Authorization": "Bearer test-admin-token"}
UNAVAILABLE = {"available": False, "place": None, "moving": None, "seen_at": None, "minutes_ago": None}


@pytest.fixture
def ask(client):
    settings = client.app.state.settings
    area = {"latitude": 10.5, "longitude": 70.5, "radius_meters": 200}
    Path(settings.private_places_path).write_text(
        json.dumps({"named": [{"name": "Tree house", **area}], "hidden": [{"name": "Secret", **area, "latitude": 10.1}]})
    )
    Path(settings.place_names_path).write_text(
        "\tनीम बाग\tsuburb\t10.011\t70.0\nNeem Bagh\tनीम बाग\tsuburb\t10.01\t70.0\n"
        "\tSuryapur\tcity\t10.05\t70.05\nHidden Village\t\tvillage\t10.1\t70.5\n"
    )

    def _ask(*pings: tuple[float, float, float], fixed: float | None = None) -> dict:
        now = datetime.now(UTC)
        with sqlite3.connect(settings.location_db_path) as conn:
            conn.execute("DELETE FROM me_locations")
            for minutes, latitude, longitude in pings:
                fixed_at = (now - timedelta(minutes=fixed)).isoformat() if fixed else None
                conn.execute(
                    "INSERT INTO me_locations (latitude, longitude, recorded_at, fixed_at) VALUES (?, ?, ?, ?)",
                    (latitude, longitude, (now - timedelta(minutes=minutes)).isoformat(), fixed_at),
                )
        response = client.get("/me/whereabouts", headers=KEY)
        assert response.status_code == 200
        assert "10." not in response.text and "70." not in response.text
        return response.json()

    return _ask


def test_only_its_own_key_opens_it_and_that_key_opens_nothing_else(client) -> None:
    assert client.get("/me/whereabouts").status_code == 401
    assert client.get("/me/whereabouts", headers=ADMIN).status_code == 401
    ping = {"latitude": 10.0, "longitude": 70.0}
    assert client.post("/me/location", json=ping, headers=KEY).status_code == 401


def test_place_names(ask) -> None:
    seen = ask((9, 10.0, 70.0), (4, 10.0, 70.0))
    assert (seen["place"], seen["moving"], seen["minutes_ago"]) == ("near Neem Bagh, Suryapur", False, 4)
    assert ask((9, 10.02, 70.0), (4, 10.0, 70.0))["moving"] is True
    assert ask((1, 10.5, 70.5))["place"] == "Tree house"
    assert ask((1, 12.9716, 77.5946))["place"] == "Home"


def test_hidden_looks_like_an_unknown_place(ask) -> None:
    hidden = ask((6, 10.3, 70.5), (1, 10.1, 70.5))
    unknown = ask((6, 40.1, 20.0), (1, 40.0, 20.0))
    assert hidden["place"] == unknown["place"] == "out"
    assert hidden["moving"] == unknown["moving"]


def test_old_positions(ask) -> None:
    assert ask((59, 10.0, 70.0))["minutes_ago"] == 59
    assert ask((61, 10.0, 70.0)) == UNAVAILABLE
    # The phone sent an old position again a minute ago.
    assert ask((1, 10.0, 70.0), fixed=30)["minutes_ago"] == 30
    assert ask((1, 10.0, 70.0), fixed=90) == UNAVAILABLE


def test_broken_places_file_gives_nothing(ask, client, caplog) -> None:
    Path(client.app.state.settings.private_places_path).write_text('{"named": [{"latitude": 10.5}], "hidden": []}')
    assert ask((1, 10.0, 70.0)) == UNAVAILABLE
    assert "10.5" not in caplog.text


def test_fix_time_shapes() -> None:
    expected = datetime(2026, 12, 28, 8, 30, 5, tzinfo=UTC)
    for value in ("2026-12-28 14:00:05", "2026 - 12 - 28 14 : 00 : 05", "1798446605", 1798446605000):
        assert parse_fix_time(value) == expected, value
    for value in (None, "", "{last_loc_age_timestamp}", "2026-13-45 99:00:00", {"a": 1}):
        assert parse_fix_time(value) is None


def test_ping_survives_a_bad_fix_time_and_an_old_database(client) -> None:
    path = client.app.state.settings.location_db_path
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE me_locations")
        conn.execute(
            "CREATE TABLE me_locations (id INTEGER PRIMARY KEY AUTOINCREMENT, latitude REAL NOT NULL, "
            "longitude REAL NOT NULL, recorded_at TEXT NOT NULL)"
        )
    initialize_location_db(path)
    for fix_time in ("nonsense", "2026-12-28 14:00:05"):
        ping = {"latitude": 10.0, "longitude": 70.0, "fix_time": fix_time}
        assert client.post("/me/location", json=ping, headers=ADMIN).status_code == 200
    with sqlite3.connect(path) as conn:
        rows = conn.execute("SELECT fixed_at FROM me_locations").fetchall()
    assert rows == [(None,), ("2026-12-28T08:30:05+00:00",)]
