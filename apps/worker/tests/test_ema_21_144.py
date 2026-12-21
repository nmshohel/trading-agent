"""Ema-21-144: M5 EMA21/EMA144 cross entries and the EMA21-close exit job."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd

from app.jobs.indicator_exit import IndicatorExitTracker, run_indicator_exits
from app.market.indicators import compute_ema
from app.mt5.client import MT5Client
from app.mt5.execution import proposal_comment
from app.mt5.market_data import CandleBar
from app.queue.locks import ExecutionLockManager
from app.strategy.ema_21_144 import Ema21144Strategy, ema21_exit_due
from app.strategy.registry import MULTI_SYMBOL_STRATEGIES, build_multi_symbol_strategy
from app.strategy.signal import StrategyContext
from tests.test_phase7_execution import FakeMT5Execution, FakeRedis, _cfg

D = Decimal
SYMBOL = "XAUUSDm"
K = 4200.0  # mirror constant
CROSS_BAR = datetime(2026, 12, 9, 12, 55, tzinfo=UTC)  # Wednesday, London/NY


def _cross_closes(mirror: bool = False) -> list[float]:
    """Down-trend then up-trend, cut so the LAST close is the EMA21 > EMA144 cross."""
    raw = [2000 - 0.5 * i for i in range(400)] + [1800 + 1.5 * i for i in range(400)]
    s = pd.Series(raw)
    fast, slow = compute_ema(s, 21), compute_ema(s, 144)
    k = next(
        i for i in range(401, len(raw)) if fast[i - 1] <= slow[i - 1] and fast[i] > slow[i]
    )
    closes = raw[: k + 1]
    return [K - c for c in closes] if mirror else closes


def _bars(closes: list[float], last_start: datetime = CROSS_BAR) -> list[CandleBar]:
    n = len(closes)
    out = []
    for i, c in enumerate(closes):
        o = closes[i - 1] if i else c
        out.append(
            CandleBar(
                symbol=SYMBOL, timeframe="M5",
                candle_time=last_start - timedelta(minutes=5 * (n - 1 - i)),
                open=D(f"{o:.2f}"), high=D(f"{max(o, c) + 0.3:.2f}"),
                low=D(f"{min(o, c) - 0.3:.2f}"), close=D(f"{c:.2f}"), volume=D("100"),
            )
        )
    return out


def _ctx(bars: list[CandleBar], **over: Any) -> StrategyContext:
    last = float(bars[-1].close)
    base: dict[str, Any] = dict(
        symbol=SYMBOL, m15_bars=[], m5_bars=bars[-200:], m5_history_bars=bars,
        current_bid=D(f"{last:.2f}"), current_ask=D(f"{last + 0.2:.2f}"),
        max_spread=D("0.50"), now_utc=bars[-1].candle_time + timedelta(minutes=5, seconds=20),
    )
    base.update(over)
    return StrategyContext(**base)


def test_buy_on_ema21_crossing_above_ema144() -> None:
    bars = _bars(_cross_closes())
    cand = Ema21144Strategy().evaluate(_ctx(bars))
    assert cand is not None
    assert cand.direction == "BUY" and cand.timeframe == "M5"
    assert cand.strategy_name == "Ema-21-144"
    assert cand.stop_loss < D(str(cand.indicators["ema144"]))  # protective SL beyond EMA144
    assert cand.reward_risk == D("10.00")  # TP parked far: the EMA21 rule exits
    assert cand.indicators["exitRule"] == "EMA21_CLOSE"


def test_sell_on_ema21_crossing_below_ema144() -> None:
    bars = _bars(_cross_closes(mirror=True))
    cand = Ema21144Strategy().evaluate(_ctx(bars))
    assert cand is not None
    assert cand.direction == "SELL"
    assert cand.stop_loss > D(str(cand.indicators["ema144"]))


def test_no_trade_without_fresh_cross_session_or_gold() -> None:
    bars = _bars(_cross_closes())
    strat = Ema21144Strategy()
    assert strat.evaluate(_ctx(bars[:-1])) is None  # bar before the cross
    late = bars[-1].candle_time + timedelta(minutes=15)
    assert strat.evaluate(_ctx(bars, now_utc=late)) is None  # stale signal
    night = _bars(_cross_closes(), last_start=datetime(2026, 12, 9, 2, 0, tzinfo=UTC))
    assert strat.evaluate(_ctx(night)) is None  # Asian session
    assert strat.evaluate(_ctx(bars, symbol="XAGUSDm")) is None  # Gold only


def test_registry_builds_ema_21_144() -> None:
    assert "Ema-21-144" in MULTI_SYMBOL_STRATEGIES
    strat = build_multi_symbol_strategy("Ema-21-144", parameters={"stopBufferAtr": 1.0})
    assert isinstance(strat, Ema21144Strategy)
    assert strat.stop_buffer_atr == D("1.0") and strat.trades_symbol("XAUUSDc")


def test_exit_rule_direction() -> None:
    up = _bars([2000 + i for i in range(60)])
    dump = _bars([2000 + i for i in range(59)] + [2000.0])
    assert not ema21_exit_due(up, "BUY") and ema21_exit_due(up, "SELL")
    assert ema21_exit_due(dump, "BUY")


# ------------------------------------------------------------------ exit job
class FakeMT5WithRates(FakeMT5Execution):
    def __init__(self, closes: list[float], last_start: datetime, **kw: Any) -> None:
        super().__init__(**kw)
        self.rates = [
            {"time": int(b.candle_time.timestamp()), "open": float(b.open),
             "high": float(b.high), "low": float(b.low), "close": float(b.close),
             "tick_volume": 100}
            for b in _bars(closes, last_start)
        ]

    def copy_rates_from_pos(self, symbol: str, tf: int, start: int, count: int) -> Any:
        return self.rates[-count:]


class FakeEventApi:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def send_event(self, **kw: Any) -> dict[str, Any]:
        self.events.append(kw)
        return {}


LAST_M5 = datetime(2026, 12, 9, 13, 50, tzinfo=UTC)
DUMP = [2000 + i for i in range(59)] + [2000.0]  # last M5 closes far below EMA21


def _position(comment: str, opened: datetime, ticket: int = 777) -> Any:
    return SimpleNamespace(
        ticket=ticket, symbol="XAUUSDc", type=0, volume=0.01, magic=260101,
        comment=comment, time=int(opened.timestamp()), price_open=2050.0,
    )


def _run(tmp_path: Path, positions: list[Any], closes: list[float] = DUMP) -> tuple[Any, Any]:
    fake = FakeMT5WithRates(closes, LAST_M5, positions=positions)
    tracker = IndicatorExitTracker(tmp_path / "state.json")
    tracker.track(proposal_id="prop_ema_1", strategy="Ema-21-144", symbol="XAUUSDc",
                  direction="BUY")
    api = FakeEventApi()
    closed = run_indicator_exits(
        client=MT5Client(mt5_module=fake), api=api, config=_cfg(),  # type: ignore[arg-type]
        locks=ExecutionLockManager("redis://unused", redis_client=FakeRedis()),
        tracker=tracker, offset_seconds=0, checked={},
        now_utc=LAST_M5 + timedelta(minutes=5, seconds=10),
    )
    return fake, (closed, api)


def test_exit_job_closes_tracked_buy_on_close_below_ema21(tmp_path: Path) -> None:
    pos = _position(proposal_comment("prop_ema_1"), opened=LAST_M5 - timedelta(minutes=30))
    fake, (closed, api) = _run(tmp_path, [pos])
    assert closed == 1
    req = fake.sent_requests[0]
    assert req["position"] == 777 and req["type"] == 1  # SELL closes the BUY
    assert "EMA21" in api.events[0]["message"]


def test_exit_job_ignores_untracked_and_pre_entry_candles(tmp_path: Path) -> None:
    other = _position(proposal_comment("prop_other"), opened=LAST_M5 - timedelta(minutes=30))
    fake, (closed, _api) = _run(tmp_path, [other])
    assert closed == 0 and not fake.sent_requests
    # Filled after the last closed candle: that candle must not trigger the exit
    fresh = _position(proposal_comment("prop_ema_1"), opened=LAST_M5 + timedelta(minutes=6))
    fake, (closed, _api) = _run(tmp_path, [fresh])
    assert closed == 0 and not fake.sent_requests


def test_tracker_persists_across_restarts(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    IndicatorExitTracker(path).track(
        proposal_id="prop_ema_9", strategy="Ema-21-144", symbol="XAUUSDc", direction="SELL"
    )
    again = IndicatorExitTracker(path)
    assert again.lookup(proposal_comment("prop_ema_9"))["direction"] == "SELL"  # type: ignore[index]
