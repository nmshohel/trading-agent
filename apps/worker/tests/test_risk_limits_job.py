"""Account loss limits: day/week records sent to the API, and their effect."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.jobs import risk_limits
from app.jobs.risk_limits import RiskLimitSync, trading_pnl_since

NOW = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)  # Wednesday; the week starts on the 28th


def _deal(when: datetime, profit: float, deal_type: int = 1, **extra: float) -> Any:
    return SimpleNamespace(time=int(when.timestamp()), type=deal_type, profit=profit, **extra)


class Api:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail = False

    def sync_risk_snapshots(self, payload: dict[str, Any]) -> None:
        if self.fail:
            raise httpx.ConnectError("down")
        self.sent.append(payload)


class Notifier:
    def __init__(self) -> None:
        self.flags: dict[str, bool] = {}

    def state_flag(self, key: str, active: bool, **_: str) -> None:
        self.flags[key] = active


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Any:
    job, api, notifier = RiskLimitSync(), Api(), Notifier()

    def _run(balance: str, equity: str, deals: Any, **runtime: Any) -> Any:
        account = SimpleNamespace(balance=Decimal(balance), equity=Decimal(equity))
        monkeypatch.setattr(risk_limits, "verify_account", lambda *_: account)
        job.run(
            client=SimpleNamespace(history_deals_get=lambda *_: deals),  # type: ignore[arg-type]
            api=api,  # type: ignore[arg-type]
            config=None,  # type: ignore[arg-type]
            runtime={
                "account": {"id": "a1"},
                "settings": {"dailyLossLimit": "10", "weeklyLossLimit": "20"},
                **runtime,
            },
            offset_seconds=0,
            notifier=notifier,  # type: ignore[arg-type]
            now_utc=NOW,
        )
        return api, notifier

    return _run


def test_pnl_counts_costs_and_skips_transfers_and_older_deals() -> None:
    day = NOW.replace(hour=0)
    deals = [
        _deal(NOW, -50, commission=-1, swap=-2, fee=-3),
        _deal(NOW, 15000, 2),
        _deal(day.replace(day=29), -500),
    ]
    assert trading_pnl_since(deals, day, 0) == Decimal("-56")
    # Server clock 3 h ahead: 01:00 server time is still the day before in UTC
    assert trading_pnl_since([_deal(day.replace(hour=1), -9)], day, 10800) == 0


def test_deposit_is_not_profit_and_does_not_hide_the_loss(run: Any) -> None:
    deals = [_deal(NOW, 15000, 2), _deal(NOW, -400), _deal(NOW.replace(day=28), -600)]
    api, notifier = run("19000", "19000", deals)
    sent = api.sent[0]
    assert (sent["date"], sent["weekStart"]) == ("2026-12-30", "2026-12-28")
    assert Decimal(sent["startingDailyEquity"]) == 19400
    assert Decimal(sent["startingWeeklyEquity"]) == 20000
    assert (sent["dailyTripped"], sent["weeklyTripped"]) == (False, False)
    assert notifier.flags == {"dailyLossLimit": False, "weeklyLossLimit": False}


def test_floating_loss_trips_the_daily_limit_and_is_sent_at_once(run: Any) -> None:
    api, _ = run("20000", "19000", [])
    run("20000", "19000", [])
    assert len(api.sent) == 1  # nothing changed within the minute
    _, notifier = run("20000", "18000", [])
    assert [s["dailyTripped"] for s in api.sent] == [False, True]
    assert notifier.flags == {"dailyLossLimit": True, "weeklyLossLimit": False}


def test_weekly_limit_trips(run: Any) -> None:
    api, _ = run("16000", "16000", [_deal(NOW.replace(day=28), -4000)])
    assert (api.sent[0]["dailyTripped"], api.sent[0]["weeklyTripped"]) == (False, True)


def test_stored_trip_keeps_the_alert_until_reset_or_a_new_period(run: Any) -> None:
    week = {"weekStart": "2026-12-28T00:00:00.000Z", "isTripped": True, "resetAt": None}
    assert run("1", "1", [], weeklySnapshot=week)[1].flags["weeklyLossLimit"] is True
    done = {**week, "resetAt": "2026-12-30T01:00:00Z"}
    assert run("1", "1", [], weeklySnapshot=done)[1].flags["weeklyLossLimit"] is False
    old = {**week, "weekStart": "2026-12-21T00:00:00.000Z"}
    assert run("1", "1", [], weeklySnapshot=old)[1].flags["weeklyLossLimit"] is False


def test_missing_history_sends_nothing_and_a_failed_send_is_retried(run: Any) -> None:
    api, _ = run("20000", "20000", None)
    assert api.sent == []
    api.fail = True
    run("20000", "20000", [])
    api.fail = False
    run("20000", "20000", [])
    assert len(api.sent) == 1
