"""Ema-20-Low-High: Gold M5 breakout of an EMA20-of-highs / EMA20-of-lows channel.

Rules (owner specification):
  BUY   a closed M5 candle closes ABOVE EMA20(high)
  SELL  a closed M5 candle closes BELOW EMA20(low)
  Exit  BUY when an M5 candle closes below EMA20(low), SELL when one closes above
        EMA20(high). The exit is managed by `app.jobs.indicator_exit`, not by the TP.
  Time  London / New York overlap only (12-16 UTC); exits run any time.

`m15_trend` keeps entries with the M15 trend: "strict" (default) = close > EMA50 >
EMA200 with EMA50 rising for BUY (mirror for SELL), "ema" = EMA50 above/below EMA200
only, "off" = no filter. Exits ignore it.

`m15_adx_min` skips sideways markets: no entry while ADX(14) on M15 is below it
(0 = off). Exits ignore it.

`fresh_break` (default on) makes the entry the FIRST close beyond the band: the bar
before closed inside it. Without it, any close beyond the band while flat enters,
so a trade stopped out mid-move would re-enter on the next candle.

The trading system requires a stop on every order (lot size comes from its distance),
so a protective SL sits beyond the opposite band (1.0 x ATR(M5) buffer, at least
1.5 x ATR from entry). The TP is parked far away (10R) so the band exit decides the trade.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

import pandas as pd

from app.market.features import is_in_allowed_session
from app.market.indicators import candles_to_dataframe, compute_adx, compute_ema
from app.mt5.market_data import CandleBar
from app.strategy.mtf_base import Direction, MtfStrategyBase, atr_of, iso_z, quantize, utc
from app.strategy.signal import SetupCandidate, StrategyContext, build_dedup_key

STRATEGY_NAME = "Ema-20-Low-High"
M5_SECONDS = 300
# M5 candles the worker fetches for the EMA bands (entries and the exit job); the
# long history lets the EMAs settle to the values a chart shows
EMA_HISTORY_BARS = 720


def ema_bands(bars: list[CandleBar], period: int = 20) -> tuple[pd.Series, pd.Series]:
    """(EMA of highs, EMA of lows) over `bars`."""
    highs = pd.Series([float(b.high) for b in bars])
    lows = pd.Series([float(b.low) for b in bars])
    return compute_ema(highs, period), compute_ema(lows, period)


def ema_band_exit_due(bars: list[CandleBar], direction: Direction, period: int = 20) -> bool:
    """True when the last closed bar closed beyond the band opposite the trade."""
    if len(bars) < period + 1:
        return False
    high_ema, low_ema = ema_bands(bars, period)
    close = float(bars[-1].close)
    level = float(low_ema.iloc[-1]) if direction == "BUY" else float(high_ema.iloc[-1])
    if level != level:  # NaN
        return False
    return close < level if direction == "BUY" else close > level


class Ema20LowHighStrategy(MtfStrategyBase):
    name = STRATEGY_NAME

    def __init__(
        self,
        *,
        strategy_id: str = STRATEGY_NAME,
        ema_period: int = 20,
        stop_buffer_atr: float = 1.0,
        min_stop_atr: float = 1.5,
        fresh_break: bool = True,
        m15_trend: str = "strict",
        m15_adx_min: float = 0.0,
        sessions: list[str] | str | None = ("LONDON_NY_OVERLAP",),  # type: ignore[assignment]
        symbols: list[str] | str | None = ("XAUUSD",),  # type: ignore[assignment]
        max_signal_age_seconds: int = 240,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("target_reward_risk", 10.0)
        super().__init__(strategy_id=strategy_id, **kwargs)
        self.ema_period = int(ema_period)
        self.stop_buffer_atr = Decimal(str(stop_buffer_atr))
        self.min_stop_atr = Decimal(str(min_stop_atr))
        self.fresh_break = bool(fresh_break)
        self.m15_trend = str(m15_trend).lower()
        self.m15_adx_min = float(m15_adx_min)
        if self.m15_trend not in ("strict", "ema", "off"):
            raise ValueError(f"m15_trend must be strict, ema or off, not {m15_trend!r}")
        if isinstance(sessions, str):
            sessions = sessions.split(",")
        self.sessions = [s.strip().upper() for s in (sessions or []) if s.strip()]
        if isinstance(symbols, str):
            symbols = symbols.split(",")
        self.symbols = tuple(s.strip().upper() for s in (symbols or []) if s.strip())
        self.max_signal_age_seconds = int(max_signal_age_seconds)

    def trades_symbol(self, symbol: str) -> bool:
        return not self.symbols or symbol.upper().startswith(self.symbols)

    def m15_trend_direction(self, m15: list[CandleBar]) -> Direction | None:
        """Direction of the M15 trend under the configured filter (None = no trend)."""
        if self.m15_trend == "strict":
            return self.m15_bias(m15)[0]
        if len(m15) < self.ema_slow:
            return None
        closes = pd.Series([float(b.close) for b in m15])
        mid = float(compute_ema(closes, self.ema_mid).iloc[-1])
        slow = float(compute_ema(closes, self.ema_slow).iloc[-1])
        if mid != mid or slow != slow or mid == slow:
            return None
        return "BUY" if mid > slow else "SELL"

    def m15_adx(self, m15: list[CandleBar], period: int = 14) -> float | None:
        """Latest ADX(14) of the closed M15 bars (None = not enough history)."""
        if len(m15) < period * 3:
            return None
        df = candles_to_dataframe(m15)
        val = float(compute_adx(df["high"], df["low"], df["close"], period).iloc[-1])
        return None if val != val else val

    def is_sideways(self, m15: list[CandleBar]) -> bool:
        """True when the sideways filter is on and the M15 ADX is below its minimum."""
        if self.m15_adx_min <= 0:
            return False
        adx = self.m15_adx(m15)
        return adx is None or adx < self.m15_adx_min

    def evaluate(self, ctx: StrategyContext) -> SetupCandidate | None:
        if not self.trades_symbol(ctx.symbol) or not self.environment_ok(ctx):
            return None
        if not is_in_allowed_session(ctx.now_utc, self.sessions):
            return None
        bars = sorted(ctx.m5_history_bars or ctx.m5_bars, key=lambda b: b.candle_time)
        if len(bars) < self.ema_period * 3:
            return None
        last = bars[-1]
        # Act only on the M5 candle that just closed (the scan runs on M3 closes)
        age = (utc(ctx.now_utc) - utc(last.candle_time)).total_seconds() - M5_SECONDS
        if age < 0 or age > self.max_signal_age_seconds:
            return None

        high_ema, low_ema = ema_bands(bars, self.ema_period)
        h0, h1 = float(high_ema.iloc[-2]), float(high_ema.iloc[-1])
        l0, l1 = float(low_ema.iloc[-2]), float(low_ema.iloc[-1])
        if any(v != v for v in (h0, h1, l0, l1)):
            return None
        c0, c1 = float(bars[-2].close), float(last.close)
        direction: Direction | None = None
        if c1 > h1 and (not self.fresh_break or c0 <= h0):
            direction = "BUY"
        elif c1 < l1 and (not self.fresh_break or c0 >= l0):
            direction = "SELL"
        if direction is None:
            return None
        m15 = sorted(ctx.m15_bars, key=lambda b: b.candle_time)
        if self.m15_trend != "off" and self.m15_trend_direction(m15) != direction:
            return None
        if self.is_sideways(m15):
            return None

        dedup_key = build_dedup_key(
            strategy_id=self.strategy_id,
            symbol=ctx.symbol,
            timeframe="M5",
            candle_time=last.candle_time,
            direction=direction,
        )
        if dedup_key in ctx.existing_dedup_keys:
            return None
        atr = atr_of(bars[-(self.atr_period * 4) :], self.atr_period)
        if atr is None:
            return None

        spread = ctx.current_spread
        if direction == "BUY":
            entry = ctx.current_ask
            band = Decimal(str(l1))
            stop = min(band - atr * self.stop_buffer_atr, entry - atr * self.min_stop_atr)
            stop = quantize(stop, self.price_digits, ROUND_FLOOR)
            risk = entry - stop
            take_profit = quantize(entry + risk * self.target_reward_risk, self.price_digits)
        else:
            entry = ctx.current_bid
            band = Decimal(str(h1))
            stop = max(
                band + atr * self.stop_buffer_atr + spread, entry + atr * self.min_stop_atr
            )
            stop = quantize(stop, self.price_digits, ROUND_CEILING)
            risk = stop - entry
            take_profit = quantize(entry - risk * self.target_reward_risk, self.price_digits)
        if risk <= 0 or spread > risk * self.max_spread_to_risk:
            return None

        p = self.ema_period
        broke = f"above EMA{p}(high)" if direction == "BUY" else f"below EMA{p}(low)"
        exit_band = f"below EMA{p}(low)" if direction == "BUY" else f"above EMA{p}(high)"
        return SetupCandidate(
            strategy_id=self.strategy_id,
            strategy_name=self.name,
            strategy_version=self.version,
            symbol=ctx.symbol,
            timeframe="M5",
            direction=direction,
            candle_time=last.candle_time,
            entry_reference=entry,
            stop_loss=stop,
            take_profit=take_profit,
            reward_risk=(abs(take_profit - entry) / risk).quantize(Decimal("0.01")),
            dedup_key=dedup_key,
            deterministic_reasons=[
                f"M5 close {c1:.2f} {broke} (high {h1:.2f} / low {l1:.2f})",
                "London / New York overlap",
                f"M15 trend filter: {self.m15_trend}",
                *(
                    [f"Not sideways: M15 ADX >= {self.m15_adx_min:g}"]
                    if self.m15_adx_min > 0
                    else []
                ),
                f"Protective SL beyond the opposite band at {stop}",
                f"Exit on an M5 close {exit_band} (TP parked at {self.target_reward_risk}R)",
            ],
            invalidation_rules=[
                f"M5 candle closes {exit_band}",
                f"Price reaches protective SL {stop}",
            ],
            indicators={
                "emaHigh": round(h1, 5),
                "emaLow": round(l1, 5),
                "m5Atr": float(atr),
                "exitRule": "EMA20_BAND_CLOSE",
                "setupKey": dedup_key,
                "breakCandle": iso_z(last.candle_time),
                "grade": "B",
            },
        )
