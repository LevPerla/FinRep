from contextlib import nullcontext
from concurrent.futures import Future
from datetime import datetime, timezone

import pandas as pd
import pytest

from src.dashboard import app as app_module


def test_reference_refresh_due_uses_latest_successful_fetch():
    now = datetime(2026, 10, 7, tzinfo=timezone.utc)

    assert app_module._reference_refresh_due([], now) is True
    assert app_module._reference_refresh_due(
        [{"fetched_at": "2026-09-29T23:59:59Z"}], now) is True
    assert app_module._reference_refresh_due(
        [{"fetched_at": "2026-09-01T00:00:00Z"},
         {"fetched_at": "2026-10-01T00:00:01Z"}], now) is False


def test_refresh_stale_reference_data_refreshes_fx_and_cpi_independently(monkeypatch):
    now = datetime(2026, 10, 7, tzinfo=timezone.utc)
    calls = []
    monkeypatch.setattr(app_module.config, "is_test_mode", lambda: False)
    monkeypatch.setattr(app_module.config, "use_sqlite_storage", lambda: True)
    monkeypatch.setattr(app_module.config, "active_database_path", lambda: "db")
    monkeypatch.setattr(app_module.config, "UNIQUE_TICKERS", {"RUB": "₽"})
    fx_rows = iter([
        [{"currency": "RUB", "date": "2026-09-29", "fetched_at": "2026-09-29T00:00:00Z"}],
        [{"currency": "RUB", "date": "2026-10-07", "fetched_at": "2026-10-07T00:00:00Z"}],
    ])
    monkeypatch.setattr(app_module, "fx_rates", lambda _database: next(fx_rows))
    monkeypatch.setattr(app_module, "cpi_observations", lambda _database: [
        {"fetched_at": "2026-10-06T00:00:00Z"}])
    monkeypatch.setattr(app_module, "fx_network_mode", lambda enabled: nullcontext())
    monkeypatch.setattr(
        app_module, "get_usd_rates",
        lambda currencies, start, end: calls.append(("fx", tuple(currencies), start, end)))
    monkeypatch.setattr(
        app_module, "refresh_official_cpi",
        lambda database: calls.append(("cpi", database)) or {"status": "done"})

    fx_result, cpi_result = app_module._refresh_stale_reference_data(now)

    assert [call[0] for call in calls] == ["fx"]
    assert fx_result == {"request": "auto", "status": "done"}
    assert cpi_result is app_module.no_update

    calls.clear()
    monkeypatch.setattr(app_module, "fx_rates", lambda _database: [
        {"currency": "RUB", "date": "2026-10-06", "fetched_at": "2026-10-06T00:00:00Z"}])
    monkeypatch.setattr(app_module, "cpi_observations", lambda _database: [
        {"fetched_at": "2026-09-01T00:00:00Z"}])

    fx_result, cpi_result = app_module._refresh_stale_reference_data(now)

    assert calls == [("cpi", "db")]
    assert fx_result is app_module.no_update
    assert cpi_result == {"status": "done"}


@pytest.mark.parametrize("recent_fetch,force_fx,repaired", [
    (False, False, True), (True, False, True), (True, True, False),
])
def test_fx_refresh_repairs_report_coverage_after_two_week_gap(monkeypatch, recent_fetch, force_fx, repaired):
    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    monkeypatch.setattr(app_module.config, "is_test_mode", lambda: False)
    monkeypatch.setattr(app_module.config, "use_sqlite_storage", lambda: True)
    monkeypatch.setattr(app_module.config, "active_database_path", lambda: "db")
    monkeypatch.setattr(app_module.config, "UNIQUE_TICKERS", {"KZT": "₸", "USD": "$"})
    monkeypatch.setattr(app_module, "fx_network_mode", lambda enabled: nullcontext())
    rows = [{"currency": "KZT", "date": "2026-11-13", "fetched_at": "2026-11-13T00:00:00Z"}]
    recent = {"currency": "KZT", "date": "2026-11-23", "fetched_at": now.isoformat()}
    if recent_fetch:
        rows.append(recent)
    monkeypatch.setattr(app_module, "fx_rates", lambda _database: list(rows))
    calls = []

    def fetch(currencies, start, end):
        calls.append((currencies, start, end))
        rows.append(recent)
        if repaired and start <= pd.Timestamp("2026-11-20") <= end:
            rows.append({**recent, "date": "2026-11-20"})

    monkeypatch.setattr(app_module, "get_usd_rates", fetch)
    result, _ = app_module._refresh_stale_reference_data(now, force_fx=force_fx, include_cpi=False)

    assert calls == [(["KZT"], pd.Timestamp("2026-11-14"), pd.Timestamp("2026-11-29"))]
    assert result["status"] == ("done" if repaired else "error")
    if repaired:
        calls.clear()
        assert app_module._refresh_stale_reference_data(now, include_cpi=False)[0] is app_module.no_update
        assert calls == []


def test_refresh_stale_reference_data_never_uses_network_in_test_mode(monkeypatch):
    monkeypatch.setattr(app_module.config, "is_test_mode", lambda: True)
    monkeypatch.setattr(
        app_module, "fx_rates", lambda _database: (_ for _ in ()).throw(AssertionError))

    assert app_module._refresh_stale_reference_data() == (
        app_module.no_update, app_module.no_update)


def test_reference_refresh_returns_immediately_and_reports_completion(monkeypatch):
    task = Future()
    submitted = []

    class Pool:
        def submit(self, fn, **kwargs):
            submitted.append((fn, kwargs))
            return task

    monkeypatch.setattr(app_module.config, "is_test_mode", lambda: False)
    monkeypatch.setattr(app_module.config, "use_sqlite_storage", lambda: True)
    monkeypatch.setattr(app_module, "_REFERENCE_REFRESH_POOL", Pool())
    monkeypatch.setattr(app_module, "_REFERENCE_REFRESH_TASK", None)

    assert app_module._start_reference_refresh(force_fx=True, include_cpi=False)
    assert app_module._take_reference_refresh_result() == (
        False, app_module.no_update, app_module.no_update)
    assert submitted == [(app_module._refresh_stale_reference_data,
                          {"force_fx": True, "include_cpi": False})]

    task.set_result(({"request": "auto", "status": "done"}, app_module.no_update))
    assert app_module._take_reference_refresh_result() == (
        True, {"request": "auto", "status": "done"}, app_module.no_update)
