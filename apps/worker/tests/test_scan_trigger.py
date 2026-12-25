"""Scan trigger (M3 and M5 closes) and the Bitcoin price drift limit."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.main import sync_market_data
from app.market.candles import CandleSyncTracker, QuoteThrottler
from app.market.instruments import CRYPTO_PROFILE, effective_deviation_points
from app.mt5.market_data import TIMEFRAME_MAP


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 25, hour, minute, tzinfo=UTC)


class FakeClient:
    def __init__(self, opens: dict[str, datetime]) -> None:
        self.opens = {TIMEFRAME_MAP[tf]: t for tf, t in opens.items()}  # type: ignore[index]

    def symbol_info_tick(self, symbol: str) -> Any:
        return SimpleNamespace(time=int(at(8, 0).timestamp()), bid=100.0, ask=101.0)

    def copy_rates_from_pos(self, symbol: str, tf: int, start: int, count: int) -> Any:
        opened = self.opens.get(tf)
        if opened is None:
            return []
        row = {"open": 1, "high": 1, "low": 1, "close": 1, "tick_volume": 1}
        return [{"time": int(opened.timestamp()), **row}]


@pytest.mark.parametrize(
    ("m3_open", "m5_open", "expected"),
    [
        (at(7, 45), at(7, 40), at(7, 48)),  # M3 just closed
        (at(7, 45), at(7, 45), at(7, 50)),  # M5 just closed: no wait for 07:51
        (at(7, 48), at(7, 45), at(7, 51)),  # next M3 close
    ],
)
def test_m3_and_m5_closes_both_advance_the_scan_mark(
    m3_open: datetime, m5_open: datetime, expected: datetime
) -> None:
    client: Any = FakeClient({"M3": m3_open, "M5": m5_open})
    api: Any = SimpleNamespace(push_market_snapshot=lambda payload: {})
    mark = sync_market_data(
        client=client,
        api=api,
        pubsub=None,
        symbol="BTCUSDm",
        offset_seconds=0,
        throttler=QuoteThrottler(),
        tracker=CandleSyncTracker(),
    )
    assert mark == expected


def test_bitcoin_drift_limit_is_75_dollars() -> None:
    assert effective_deviation_points(CRYPTO_PROFILE, 1500, Decimal("0.01")) == 7500
