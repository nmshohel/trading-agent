"""Broker server offset detection while some markets are closed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from app.main import reset_candle_marks_on_offset_change
from app.market.candles import CandleSyncTracker
from app.mt5.market_data import CandleBar, detect_live_server_offset


class FakeClient:
    def __init__(self, ages: dict[str, int], offset: int = 0) -> None:
        now = int(datetime.now(UTC).timestamp())
        self.ticks = {s: SimpleNamespace(time=now + offset - age) for s, age in ages.items()}

    def symbol_info_tick(self, symbol: str) -> Any:
        return self.ticks.get(symbol)


def test_closed_gold_market_does_not_shift_the_offset() -> None:
    client: Any = FakeClient({"XAUUSDm": 45900, "BTCUSDm": 1})
    assert detect_live_server_offset(client, "XAUUSDm", "BTCUSDm") == 0


def test_real_broker_offset_is_still_detected() -> None:
    client: Any = FakeClient({"XAUUSDm": 45900, "BTCUSDm": 1}, offset=7200)
    assert detect_live_server_offset(client, "XAUUSDm", "BTCUSDm") == 7200


def test_missing_ticks_fall_back_to_zero() -> None:
    client: Any = FakeClient({})
    assert detect_live_server_offset(client, "XAUUSDm", "BTCUSDm") == 0


def test_offset_change_clears_future_candle_marks() -> None:
    real = datetime(2026, 12, 25, 8, 0, tzinfo=UTC)
    future = real + timedelta(hours=14)

    def bar(at: datetime) -> CandleBar:
        one = Decimal("1")
        return CandleBar(
            symbol="BTCUSDm", timeframe="M3", candle_time=at,
            open=one, high=one, low=one, close=one, volume=one,
        )

    tracker = CandleSyncTracker()
    tracker.mark_synced(bar(future))
    scanned = {"BTCUSDm": future}
    checked = {1: future}

    marks: dict[str, Any] = {
        "last_scanned": scanned, "exit_checked": checked, "tracker": tracker
    }
    assert not reset_candle_marks_on_offset_change(0, 0, **marks)
    assert scanned and checked and not tracker.filter_unsynced([bar(real)])

    assert reset_candle_marks_on_offset_change(-50400, 0, **marks)
    assert not scanned and not checked
    assert tracker.filter_unsynced([bar(real)])
