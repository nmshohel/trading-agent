"""Shared building blocks for multi-symbol M15/M5-analysis, M3-entry strategies.

Every strategy built on `MtfStrategyBase` gets identical, already-tested plumbing:
environment filters (session / weekend / rollover / blackout / cooldown / spread),
a stale-candle guard, the M15 EMA bias, ATR helpers, structural SL + target
construction with spread and room-to-run checks, confluence grading, and
SetupCandidate assembly. Subclasses only implement the setup-specific logic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any, Literal

from app.market.features import (
    active_blackout_at,
    is_in_allowed_session,
    is_in_rollover_break,
    is_weekend_market_closed,
)
from app.market.indicators import (
    candles_to_dataframe,
    compute_atr,
    compute_ema,
    compute_indicator_frame,
)
from app.market.smc import body_ratio
from app.mt5.market_data import CandleBar
from app.strategy.base import BaseStrategy
from app.strategy.signal import SetupCandidate, StrategyContext, build_dedup_key

Direction = Literal["BUY", "SELL"]
M3_SECONDS = 180


def utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def iso_z(dt: datetime) -> str:
    return utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def quantize(value: Decimal, digits: int, rounding: str = ROUND_HALF_UP) -> Decimal:
    return value.quantize(Decimal("1").scaleb(-digits), rounding=rounding)


def atr_of(bars: list[CandleBar], period: int = 14) -> Decimal | None:
    """Latest Wilder ATR of closed bars, or None when not computable."""
    if len(bars) < period + 1:
        return None
    df = candles_to_dataframe(bars)
    val = float(compute_atr(df["high"], df["low"], df["close"], period).iloc[-1])
    if val != val or val <= 0:  # NaN / non-positive
        return None
    return Decimal(str(val))


def sweep_and_reclaim(
    bars: list[CandleBar], start_idx: int, level: Decimal, direction: Direction
) -> tuple[int, Decimal] | None:
    """Liquidity sweep of `level` followed by the FIRST close back inside on the last bar.

    BUY: some bar at/after `start_idx` traded below `level`, every close since that
    break (excluding the last bar) stayed at/below `level`, and the last bar closes
    above it. Returns (extreme_index, extreme_price) of the sweep. SELL mirrors.
    """
    n = len(bars)
    if n == 0 or start_idx >= n:
        return None
    start_idx = max(0, start_idx)
    last = bars[-1]
    if direction == "BUY":
        broke = [i for i in range(start_idx, n) if bars[i].low < level]
        if not broke or last.close <= level:
            return None
        first = broke[0]
        if any(b.close > level for b in bars[first : n - 1]):
            return None
        ext = min(range(first, n), key=lambda k: bars[k].low)
        return ext, bars[ext].low
    broke = [i for i in range(start_idx, n) if bars[i].high > level]
    if not broke or last.close >= level:
        return None
    first = broke[0]
    if any(b.close < level for b in bars[first : n - 1]):
        return None
    ext = max(range(first, n), key=lambda k: bars[k].high)
    return ext, bars[ext].high


class MtfStrategyBase(BaseStrategy):
    """Base class: subclasses implement `_find_setup` and call `_finalize`."""

    name = "mtf_base"

    def __init__(
        self,
        *,
        strategy_id: str,
        version: str = "1.0.0",
        ema_mid: int = 50,
        ema_slow: int = 200,
        bias_slope_bars: int = 6,
        atr_period: int = 14,
        sl_buffer_atr: float = 0.30,
        min_sl_atr_m3: float = 0.80,
        max_sl_atr_m5: float = 2.00,
        max_spread_to_risk: float = 0.25,
        min_room_r: float = 1.0,
        target_reward_risk: float = 2.0,
        min_score: int = 3,
        price_digits: int = 2,
    ) -> None:
        self.strategy_id = strategy_id
        self.version = version
        self.ema_mid = ema_mid
        self.ema_slow = ema_slow
        self.bias_slope_bars = bias_slope_bars
        self.atr_period = atr_period
        self.sl_buffer_atr = Decimal(str(sl_buffer_atr))
        self.min_sl_atr_m3 = Decimal(str(min_sl_atr_m3))
        self.max_sl_atr_m5 = Decimal(str(max_sl_atr_m5))
        self.max_spread_to_risk = Decimal(str(max_spread_to_risk))
        self.min_room_r = Decimal(str(min_room_r))
        self.target_reward_risk = Decimal(str(target_reward_risk))
        self.min_score = min_score
        self.price_digits = price_digits

    # ------------------------------------------------------------------ filters
    def environment_ok(self, ctx: StrategyContext) -> bool:
        if ctx.current_bid <= 0 or ctx.current_ask <= 0 or ctx.current_spread < 0:
            return False
        if ctx.current_spread > ctx.max_spread:
            return False
        if ctx.weekend_closed and is_weekend_market_closed(ctx.now_utc):
            return False
        if ctx.enforce_rollover and is_in_rollover_break(
            ctx.now_utc,
            rollover_start_utc=ctx.rollover_start_utc,
            rollover_end_utc=ctx.rollover_end_utc,
        ):
            return False
        if not is_in_allowed_session(ctx.now_utc, ctx.allowed_sessions):
            return False
        if active_blackout_at(ctx.now_utc, ctx.blackouts) is not None:
            return False
        if ctx.cooldown_until is not None and utc(ctx.now_utc) < utc(ctx.cooldown_until):
            return False
        return True

    @staticmethod
    def m3_is_fresh(ctx: StrategyContext, m3: list[CandleBar]) -> bool:
        """The trigger candle must have closed within the last ~2 minutes."""
        close_time = utc(m3[-1].candle_time) + timedelta(seconds=M3_SECONDS)
        return utc(ctx.now_utc) - close_time <= timedelta(seconds=120)

    def m15_bias(self, m15: list[CandleBar]) -> tuple[Direction | None, dict[str, Any]]:
        """close > EMA50 > EMA200 with rising EMA50 -> BUY; mirror -> SELL; else None."""
        if len(m15) < self.ema_slow + self.bias_slope_bars:
            return None, {}
        df = candles_to_dataframe(m15)
        ema_mid = compute_ema(df["close"], self.ema_mid)
        ema_slow = compute_ema(df["close"], self.ema_slow)
        vals = (
            float(df["close"].iloc[-1]),
            float(ema_mid.iloc[-1]),
            float(ema_slow.iloc[-1]),
            float(ema_mid.iloc[-1 - self.bias_slope_bars]),
        )
        if any(v != v for v in vals):
            return None, {}
        close, mid, slow, prior = vals
        info = {
            "close": round(close, 5),
            "ema50": round(mid, 5),
            "ema200": round(slow, 5),
            "ema50Slope": round(mid - prior, 5),
        }
        if close > mid > slow and mid > prior:
            return "BUY", info
        if close < mid < slow and mid < prior:
            return "SELL", info
        return None, info

    @staticmethod
    def rsi_m5(m5: list[CandleBar]) -> float | None:
        df = compute_indicator_frame(m5, ema_fast=5, ema_mid=5, ema_slow=5)
        if df.empty:
            return None
        val = float(df["rsi"].iloc[-1])
        return None if val != val else val

    # ------------------------------------------------------------- confluence
    @staticmethod
    def common_confluence(
        ctx: StrategyContext,
        m3: list[CandleBar],
        direction: Direction,
        atr3: Decimal,
        bias: Direction | None,
    ) -> tuple[int, list[str], dict[str, bool]]:
        """Bias alignment (+2), displacement (+1), volume expansion (+1), overlap (+1)."""
        score = 0
        reasons: list[str] = []
        last = m3[-1]
        if bias == direction:
            score += 2
            reasons.append(f"M15 trend aligned ({direction})")
        bullish = last.close > last.open
        displacement = (
            (bullish if direction == "BUY" else not bullish)
            and body_ratio(last) >= 0.5
            and abs(last.close - last.open) >= atr3 * Decimal("0.5")
        )
        if displacement:
            score += 1
            reasons.append("M3 displacement candle on the trigger")
        vols = [float(b.volume) for b in m3[-21:-1]]
        avg = sum(vols) / len(vols) if vols else 0.0
        vol_exp = avg > 0 and float(last.volume) >= avg * 1.2
        if vol_exp:
            score += 1
            reasons.append("M3 tick-volume expansion on trigger")
        if 12 <= utc(ctx.now_utc).hour < 16:
            score += 1
            reasons.append("London/New York overlap liquidity window")
        return score, reasons, {"displacement": displacement, "volumeExpansion": vol_exp}

    # --------------------------------------------------------------- finalize
    def finalize(
        self,
        *,
        ctx: StrategyContext,
        m3: list[CandleBar],
        m5: list[CandleBar],
        direction: Direction,
        extreme: Decimal,
        atr3: Decimal,
        atr5: Decimal,
        score: int,
        reasons: list[str],
        invalidation: list[str],
        indicators: dict[str, Any],
        setup_key: str,
        target_price: Decimal | None = None,
        room_lookback: int = 48,
    ) -> SetupCandidate | None:
        """Build SL/TP from the structural `extreme`, run risk sanity checks, grade."""
        if setup_key in ctx.existing_dedup_keys:
            return None
        last = m3[-1]
        dedup_key = build_dedup_key(
            strategy_id=self.strategy_id,
            symbol=ctx.symbol,
            timeframe="M3",
            candle_time=last.candle_time,
            direction=direction,
        )
        if dedup_key in ctx.existing_dedup_keys:
            return None

        spread = ctx.current_spread
        buffer = atr3 * self.sl_buffer_atr
        min_risk = atr3 * self.min_sl_atr_m3
        if direction == "BUY":
            entry = ctx.current_ask
            stop = extreme - buffer
            if entry - stop < min_risk:
                stop = entry - min_risk
            stop = quantize(stop, self.price_digits, ROUND_FLOOR)
            risk = entry - stop
        else:
            entry = ctx.current_bid
            stop = extreme + buffer + spread
            if stop - entry < min_risk:
                stop = entry + min_risk
            stop = quantize(stop, self.price_digits, ROUND_CEILING)
            risk = stop - entry
        if risk <= 0 or risk > atr5 * self.max_sl_atr_m5:
            return None
        if spread > risk * self.max_spread_to_risk:
            return None

        if target_price is not None:
            take_profit = quantize(target_price, self.price_digits)
            reward = (take_profit - entry) if direction == "BUY" else (entry - take_profit)
            if reward < risk * self.target_reward_risk:
                return None
        else:
            rng = m5[-room_lookback:] if m5 else m3
            if direction == "BUY":
                room = max(b.high for b in rng) - entry
                take_profit = quantize(entry + risk * self.target_reward_risk, self.price_digits)
            else:
                room = entry - min(b.low for b in rng)
                take_profit = quantize(entry - risk * self.target_reward_risk, self.price_digits)
            if room < risk * self.min_room_r:
                return None
        reward_risk = (abs(take_profit - entry) / risk).quantize(Decimal("0.01"))

        if score < self.min_score:
            return None
        grade = "A+" if score >= 7 else "A" if score >= 5 else "B"
        reasons = [f"Setup grade {grade} (confluence score {score})", *reasons]
        indicators = {
            **indicators,
            "m3Atr": float(atr3),
            "m5Atr": float(atr5),
            "setupKey": setup_key,
            "score": score,
            "grade": grade,
        }
        return SetupCandidate(
            strategy_id=self.strategy_id,
            strategy_name=self.name,
            strategy_version=self.version,
            symbol=ctx.symbol,
            timeframe="M3",
            direction=direction,
            candle_time=last.candle_time,
            entry_reference=entry,
            stop_loss=stop,
            take_profit=take_profit,
            reward_risk=reward_risk,
            dedup_key=dedup_key,
            deterministic_reasons=reasons,
            invalidation_rules=invalidation,
            indicators=indicators,
        )

    # ---------------------------------------------------------------- shared
    def prepare(
        self, ctx: StrategyContext, *, min_m3: int = 40, min_m5: int = 30
    ) -> tuple[list[CandleBar], list[CandleBar], list[CandleBar]] | None:
        """Environment + data sufficiency + freshness. None -> no evaluation.

        ATRs are deliberately NOT computed here: subclasses run their cheap pattern
        check first and call `atrs()` only when a pattern is present.
        """
        if not self.environment_ok(ctx):
            return None
        m15 = sorted(ctx.m15_bars, key=lambda b: b.candle_time)
        m5 = sorted(ctx.m5_bars, key=lambda b: b.candle_time)
        m3 = sorted(ctx.m3_bars, key=lambda b: b.candle_time)
        if len(m3) < min_m3 or len(m5) < min_m5 or len(m15) < 2:
            return None
        if not self.m3_is_fresh(ctx, m3):
            return None
        return m15, m5, m3

    def atrs(
        self, m3: list[CandleBar], m5: list[CandleBar]
    ) -> tuple[Decimal, Decimal] | None:
        atr3 = atr_of(m3[-(self.atr_period * 4) :], self.atr_period)
        atr5 = atr_of(m5[-(self.atr_period * 4) :], self.atr_period)
        if atr3 is None or atr5 is None:
            return None
        return atr3, atr5
