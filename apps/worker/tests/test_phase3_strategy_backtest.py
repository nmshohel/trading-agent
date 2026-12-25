"""Phase 3 tests: indicators, session / rollover helpers and the candle CSV loader."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from app.market.features import is_in_rollover_break
from app.market.indicators import latest_indicators
from app.mt5.market_data import CandleBar
from backtest.data_loader import (
    generate_synthetic_trend_m15,
    load_candles_csv,
    resample_to_h1,
    save_candles_csv,
)


def _build_trend_bars(
    *,
    timeframe: str,
    count: int,
    direction: str = "UP",
    start_utc: datetime | None = None,
) -> list[CandleBar]:
    step_min = 60 if timeframe == "H1" else 15
    start = start_utc or datetime(2026, 11, 2, 8, 0, 0, tzinfo=UTC)
    sign = Decimal("1") if direction == "UP" else Decimal("-1")
    price = Decimal("2600.00")
    bars: list[CandleBar] = []
    for i in range(count):
        ts = start + timedelta(minutes=step_min * i)
        o = price
        c = price + (sign * Decimal("0.80"))
        bars.append(
            CandleBar(
                symbol="XAUUSDc",
                timeframe=timeframe,  # type: ignore[arg-type]
                candle_time=ts,
                open=o,
                high=max(o, c) + Decimal("0.60"),
                low=min(o, c) - Decimal("0.60"),
                close=c,
                volume=Decimal("200"),
            )
        )
        price = c
    return bars


def _build_setup_bars(direction: str = "UP") -> tuple[list[CandleBar], list[CandleBar]]:
    h1 = _build_trend_bars(timeframe="H1", count=60, direction=direction)
    m15 = _build_trend_bars(timeframe="M15", count=60, direction=direction)
    # Shape final two M15 closed bars into a clear pullback + continuation close
    prev = m15[-2]
    last = m15[-1]
    ind_before = latest_indicators(m15[:-1])
    assert ind_before is not None
    ema20 = Decimal(str(ind_before.ema_20))

    if direction == "UP":
        m15[-2] = prev.model_copy(
            update={
                "open": ema20 + Decimal("1.50"),
                "high": ema20 + Decimal("2.00"),
                "low": ema20 - Decimal("0.40"),
                "close": ema20 + Decimal("0.10"),
            }
        )
        m15[-1] = last.model_copy(
            update={
                "open": ema20 + Decimal("0.10"),
                "high": ema20 + Decimal("3.20"),
                "low": ema20 - Decimal("0.20"),
                "close": ema20 + Decimal("2.80"),
            }
        )
    else:
        m15[-2] = prev.model_copy(
            update={
                "open": ema20 - Decimal("1.50"),
                "high": ema20 + Decimal("0.40"),
                "low": ema20 - Decimal("2.00"),
                "close": ema20 - Decimal("0.10"),
            }
        )
        m15[-1] = last.model_copy(
            update={
                "open": ema20 - Decimal("0.10"),
                "high": ema20 + Decimal("0.20"),
                "low": ema20 - Decimal("3.20"),
                "close": ema20 - Decimal("2.80"),
            }
        )
    return h1, m15


def test_indicators_compute_deterministically() -> None:
    bars = _build_trend_bars(timeframe="M15", count=60, direction="UP")
    ind = latest_indicators(bars)
    assert ind is not None
    assert ind.ema_20 > ind.ema_50
    assert 50.0 < ind.rsi_14 <= 100.0
    assert ind.atr_14 > 0.0


def test_rollover_break_window() -> None:
    assert is_in_rollover_break(datetime(2026, 11, 3, 21, 30, 0, tzinfo=UTC)) is True
    assert is_in_rollover_break(datetime(2026, 11, 3, 13, 0, 0, tzinfo=UTC)) is False


def test_candle_csv_roundtrip_and_h1_resample(tmp_path: Path) -> None:
    bars = generate_synthetic_trend_m15(num_bars=420, direction="UP")
    csv_path = tmp_path / "xauusdc_m15.csv"
    save_candles_csv(bars, csv_path)
    loaded = load_candles_csv(csv_path)
    assert len(loaded) == len(bars)
    assert loaded[0] == bars[0] and loaded[-1] == bars[-1]
    assert len(resample_to_h1(loaded)) >= 100
