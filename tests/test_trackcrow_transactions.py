"""Tests for the Trackcrow transaction search service."""

import re
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.services.trackcrow_transactions import (
    TransactionSearchFilters,
    _fetch_transaction_rows,
    search_trackcrow_transactions,
)
from shared.settings import get_mcp_settings

_WACLI_SOCKET = "/tmp/wacli-test.sock"
_PERSONAL_TARGET = "15550001111@s.whatsapp.net"


def _build_settings(runtime_config):
    runtime_config(
        {
            "WHATSAPP_ENABLED": True,
            "WHATSAPP_SOCKET_PATH": _WACLI_SOCKET,
            "WHATSAPP_TARGET_PERSONAL": _PERSONAL_TARGET,
        }
    )
    return get_mcp_settings()


def test_transaction_search_requires_at_least_one_filter(runtime_config) -> None:
    settings = _build_settings(runtime_config)

    with pytest.raises(ValueError, match="at least one filter"):
        search_trackcrow_transactions(settings=settings)


def test_transaction_search_rejects_invalid_start_date(runtime_config) -> None:
    settings = _build_settings(runtime_config)

    with pytest.raises(ValueError, match="start_date must be a valid ISO-8601"):
        search_trackcrow_transactions(settings=settings, start_date="today")


def test_transaction_search_rejects_descending_date_range(runtime_config) -> None:
    settings = _build_settings(runtime_config)

    with pytest.raises(ValueError, match="start_date must be earlier"):
        search_trackcrow_transactions(
            settings=settings,
            start_date="2026-01-02",
            end_date="2026-01-01",
        )


def test_transaction_search_passes_validated_filters_to_fetcher(monkeypatch, runtime_config) -> None:
    settings = _build_settings(runtime_config)
    captured: dict[str, object] = {}

    def _fake_fetch_transaction_rows(**kwargs):
        captured.update(kwargs)
        return [
            {
                "id": 41,
                "timestamp": datetime(2026, 1, 1, 12, 30, tzinfo=UTC),
                "amount": Decimal("120.50"),
                "recipient": "Push Medical Store",
                "recipient_name": "Push Medical Store",
                "category": "Health",
                "subcategory": "Medicine",
                "type": "UPI",
                "remarks": "cough syrup",
                "location": "Bangalore",
            }
        ]

    monkeypatch.setattr(
        "app.services.trackcrow_transactions._fetch_transaction_rows",
        _fake_fetch_transaction_rows,
    )

    result = search_trackcrow_transactions(
        settings=settings,
        recipient=" Push ",
        keyword=" syrup ",
        category="Health",
        start_date="2026-01-01",
        end_date="2026-01-31",
        limit=99,
    )

    assert result["success"] is True
    assert result["count"] == 1
    assert result["transactions"][0]["amount"] == 120.5
    assert result["transactions"][0]["timestamp"] == "2026-01-01T12:30:00Z"
    assert captured["dsn"] == "postgres://trackcrow"
    assert captured["user_uuid"] == "trackcrow-user-uuid"
    assert captured["filters"] == TransactionSearchFilters(
        recipient="Push",
        keyword="syrup",
        category="Health",
        start_date="2026-01-01",
        end_date="2026-01-31",
        limit=50,
    )


def test_transaction_search_returns_safe_failure_on_fetch_error(monkeypatch, runtime_config) -> None:
    settings = _build_settings(runtime_config)

    def _boom(**_kwargs):
        raise RuntimeError("database offline")

    monkeypatch.setattr("app.services.trackcrow_transactions._fetch_transaction_rows", _boom)

    result = search_trackcrow_transactions(settings=settings, keyword="milk")

    assert result == {
        "success": False,
        "message": "Failed to search Trackcrow transactions",
    }


# Columns of the Trackcrow tables the search reads, as created by Trackcrow's
# Prisma migrations. Fields without @map keep their camelCase name.
_TRACKCROW_COLUMNS = {
    "transaction": {
        "id", "uuid", "user_uuid", "recipient_id", "category_id", "subcategory_id",
        "account_id", "classification_source", "classification_rule_id",
        "classification_changed_at", "amount", "currency", "type", "source",
        "recipient_raw", "recipient_name", "reference", "remarks", "location_raw",
        "timestamp", "createdAt", "updatedAt",
    },
    "recipient": {
        "id", "uuid", "user_uuid", "displayName", "note", "normalized_name",
        "createdAt", "updatedAt",
    },
    "category": {"id", "uuid", "user_uuid", "name", "createdAt", "updatedAt"},
    "subcategory": {
        "id", "uuid", "user_uuid", "categoryId", "name", "createdAt", "updatedAt",
    },
}


def _capture_query(monkeypatch, filters: TransactionSearchFilters) -> tuple[str, list]:
    captured: dict[str, object] = {}

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, query, params):
            captured["query"] = query
            captured["params"] = params

        def fetchall(self):
            return []

    class _Connection(_Cursor):
        def cursor(self):
            return _Cursor()

    class _Psycopg:
        @staticmethod
        def connect(*_args, **_kwargs):
            return _Connection()

    monkeypatch.setattr(
        "app.services.trackcrow_transactions._load_psycopg",
        lambda: (_Psycopg, object()),
    )
    _fetch_transaction_rows(
        dsn="postgres://trackcrow",
        user_uuid="trackcrow-user-uuid",
        filters=filters,
        start_bound=datetime(2026, 1, 1, tzinfo=UTC),
        end_bound=datetime(2026, 1, 31, tzinfo=UTC),
    )
    return captured["query"], captured["params"]


def test_transaction_search_query_uses_existing_trackcrow_columns(monkeypatch) -> None:
    query, params = _capture_query(
        monkeypatch,
        TransactionSearchFilters(recipient="Push", keyword="syrup", category="Health"),
    )

    aliases = dict(
        (alias, table)
        for table, alias in re.findall(r'"public"\."(\w+)"\s+(\w+)', query)
    )
    assert set(aliases.values()) <= set(_TRACKCROW_COLUMNS)

    references = re.findall(r'\b(\w+)\."(\w+)"', query)
    references = [(alias, column) for alias, column in references if alias != "public"]
    assert references
    unknown = [
        f'{alias}."{column}"'
        for alias, column in references
        if column not in _TRACKCROW_COLUMNS[aliases[alias]]
    ]
    assert unknown == []
    assert query.count("%s") == len(params)


def test_transaction_search_query_selects_serialized_keys(monkeypatch) -> None:
    query, _params = _capture_query(monkeypatch, TransactionSearchFilters(keyword="milk"))
    select_list = query.split("SELECT", 1)[1].split("FROM", 1)[0]

    names = set()
    for item in select_list.split(","):
        alias = re.search(r"\bAS (\w+)\s*$", item.strip())
        names.add(alias.group(1) if alias else re.search(r'"(\w+)"\s*$', item.strip()).group(1))

    assert names == {
        "id", "timestamp", "amount", "recipient", "recipient_name", "category",
        "subcategory", "type", "remarks", "location",
    }
