"""Ema-21-144: Gold M5 EMA21 / EMA144 crossover with an EMA21 close exit.

Rules (owner specification):
  BUY   the closed M5 EMA21 crosses ABOVE EMA144 (it was at/below on the bar before)
  SELL  the closed M5 EMA21 crosses BELOW EMA144
  Exit  BUY when an M5 candle closes below EMA21, SELL when one closes above it.
        The exit is managed by `app.jobs.indicator_exit`, not by the TP.
  Time  London + New York sessions only (Gold profile: 07-21 UTC); exits run any time.

The trading system requires a stop on every order (lot size comes from its distance),
so a protective SL sits beyond EMA144 (0.5 x ATR(M5) buffer, at least 1 x ATR). The TP
is parked far away (`target_reward_risk`, 10R) so the EMA21 exit decides the trade.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

import pandas as pd

from app.market.indicators import compute_ema
from app.mt5.market_data import CandleBar
from app.strategy.mtf_base import Direction, MtfStrategyBase, atr_of, iso_z, quantize, utc
from app.strategy.signal import SetupCandidate, StrategyContext, build_dedup_key

STRATEGY_NAME = "Ema-21-144"
M5_SECONDS = 300
# Enough M5 history for EMA144 to match the chart (seed weight < 0.01%)
EMA_HISTORY_BARS = 720


def ema_pair(
    bars: list[CandleBar], fast: int = 21, slow: int = 144
) -> tuple[pd.Series, pd.Series, pd.Series]:
    closes = pd.Series([float(b.close) for b in bars])
    return closes, compute_ema(closes, fast), compute_ema(closes, slow)


def ema21_exit_due(bars: list[CandleBar], direction: Direction, fast: int = 21) -> bool:
    """True when the last closed bar closed on the wrong side of EMA(fast)."""
    if len(bars) < fast + 1:
        return False
    closes = pd.Series([float(b.close) for b in bars])
    ema = float(compute_ema(closes, fast).iloc[-1])
    close = float(closes.iloc[-1])
    if ema != ema:
        return False
    return close < ema if direction == "BUY" else close > ema


class Ema21144Strategy(MtfStrategyBase):
    name = STRATEGY_NAME

    def __init__(
        self,
        *,
        strategy_id: str = STRATEGY_NAME,
        ema_fast: int = 21,
        ema_cross_slow: int = 144,
        stop_buffer_atr: float = 0.5,
        min_stop_atr: float = 1.0,
        symbols: list[str] | str | None = ("XAUUSD",),  # type: ignore[assignment]
        max_signal_age_seconds: int = 240,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("target_reward_risk", 10.0)
        super().__init__(strategy_id=strategy_id, **kwargs)
        self.ema_fast = int(ema_fast)
        self.ema_cross_slow = int(ema_cross_slow)
        self.stop_buffer_atr = Decimal(str(stop_buffer_atr))
        self.min_stop_atr = Decimal(str(min_stop_atr))
        if isinstance(symbols, str):
            symbols = symbols.split(",")
        self.symbols = tuple(s.strip().upper() for s in (symbols or []) if s.strip())
        self.max_signal_age_seconds = int(max_signal_age_seconds)

    def trades_symbol(self, symbol: str) -> bool:
        return not self.symbols or symbol.upper().startswith(self.symbols)

    def evaluate(self, ctx: StrategyContext) -> SetupCandidate | None:
        if not self.trades_symbol(ctx.symbol) or not self.environment_ok(ctx):
            return None
        bars = sorted(ctx.m5_history_bars or ctx.m5_bars, key=lambda b: b.candle_time)
        if len(bars) < self.ema_cross_slow + 2:
            return None
        last = bars[-1]
        # Act only on the M5 candle that just closed (the scan runs on M3 closes)
        age = (utc(ctx.now_utc) - utc(last.candle_time)).total_seconds() - M5_SECONDS
        if age < 0 or age > self.max_signal_age_seconds:
            return None

        _closes, fast, slow = ema_pair(bars, self.ema_fast, self.ema_cross_slow)
        f0, f1, s0, s1 = (
            float(fast.iloc[-2]),
            float(fast.iloc[-1]),
            float(slow.iloc[-2]),
            float(slow.iloc[-1]),
        )
        if any(v != v for v in (f0, f1, s0, s1)):
            return None
        direction: Direction | None = None
        if f0 <= s0 and f1 > s1:
            direction = "BUY"
        elif f0 >= s0 and f1 < s1:
            direction = "SELL"
        if direction is None:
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

        ema_slow = Decimal(str(s1))
        spread = ctx.current_spread
        if direction == "BUY":
            entry = ctx.current_ask
            stop = min(ema_slow - atr * self.stop_buffer_atr, entry - atr * self.min_stop_atr)
            stop = quantize(stop, self.price_digits, ROUND_FLOOR)
            risk = entry - stop
            take_profit = quantize(entry + risk * self.target_reward_risk, self.price_digits)
        else:
            entry = ctx.current_bid
            stop = max(
                ema_slow + atr * self.stop_buffer_atr + spread, entry + atr * self.min_stop_atr
            )
            stop = quantize(stop, self.price_digits, ROUND_CEILING)
            risk = stop - entry
            take_profit = quantize(entry - risk * self.target_reward_risk, self.price_digits)
        if risk <= 0 or spread > risk * self.max_spread_to_risk:
            return None

        cross = "above" if direction == "BUY" else "below"
        side = "below" if direction == "BUY" else "above"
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
                f"M5 EMA{self.ema_fast} crossed {cross} EMA{self.ema_cross_slow} "
                f"({f1:.2f} vs {s1:.2f})",
                f"Protective SL beyond EMA{self.ema_cross_slow} at {stop}",
                f"Exit on an M5 close {side} EMA{self.ema_fast} (TP parked at "
                f"{self.target_reward_risk}R)",
            ],
            invalidation_rules=[
                f"M5 candle closes {side} EMA{self.ema_fast}",
                f"Price reaches protective SL {stop}",
            ],
            indicators={
                "ema21": round(f1, 5),
                "ema144": round(s1, 5),
                "m5Atr": float(atr),
                "exitRule": "EMA21_CLOSE",
                "setupKey": dedup_key,
                "crossCandle": iso_z(last.candle_time),
                "grade": "B",
            },
        )
