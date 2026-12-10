"""ICT Turtle Soup — false breakout of a key level, M15/M5 levels, M3 entry.

Key liquidity levels (BUY uses lows, SELL uses highs):
  * PDL / PDH  previous UTC day's low / high (from M15 candles)
  * ASL / ASH  today's Asian session (00:00–07:00 UTC) low / high, after 07:00 UTC
  * M15 swing  lowest low / highest high of the M15 bars before the last few

Rules (BUY; SELL mirrors):
1. Sweep    Within the last `sweep_window` M3 bars price traded BELOW the level by no
            more than `max_sweep_atr` x ATR(M5) (a deeper move is a real breakout).
2. Reclaim  The last closed M3 candle is the FIRST close back above the level since
            the break (the breakout failed -> trapped breakout sellers).
3. Context  M15 trend is not bearish (aligned bias adds confluence).
4. Risk     SL beyond the sweep extreme (+ATR buffer), TP = 2R with room to run.
One trade per level per day (setup key).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.mt5.market_data import CandleBar
from app.strategy.mtf_base import Direction, MtfStrategyBase, sweep_and_reclaim, utc
from app.strategy.signal import SetupCandidate, StrategyContext

STRATEGY_NAME = "turtle_soup_v1"
LEVEL_WEIGHT = {"PD": 2, "ASIA": 1, "M15_SWING": 1}


def key_levels(
    m15: list[CandleBar], now: datetime, direction: Direction, swing_bars: int = 20
) -> list[tuple[str, Decimal]]:
    """Return [(kind, price)] liquidity levels relevant to `direction`, strongest first."""
    now_u = utc(now)
    today = now_u.date()
    yesterday_bars = [b for b in m15 if utc(b.candle_time).date() < today]
    levels: list[tuple[str, Decimal]] = []
    if yesterday_bars:
        prev_day = max(utc(b.candle_time).date() for b in yesterday_bars)
        day = [b for b in yesterday_bars if utc(b.candle_time).date() == prev_day]
        levels.append(
            ("PD", min(b.low for b in day) if direction == "BUY" else max(b.high for b in day))
        )
    if now_u.hour >= 7:
        start = datetime(today.year, today.month, today.day, tzinfo=UTC)
        asia = [
            b for b in m15 if start <= utc(b.candle_time) < start + timedelta(hours=7)
        ]
        if asia:
            levels.append(
                (
                    "ASIA",
                    min(b.low for b in asia) if direction == "BUY" else max(b.high for b in asia),
                )
            )
    swing = m15[-(swing_bars + 2) : -2]
    if swing:
        levels.append(
            (
                "M15_SWING",
                min(b.low for b in swing) if direction == "BUY" else max(b.high for b in swing),
            )
        )
    return levels


class TurtleSoupV1Strategy(MtfStrategyBase):
    name = STRATEGY_NAME

    def __init__(
        self,
        *,
        strategy_id: str = STRATEGY_NAME,
        sweep_window: int = 10,
        max_sweep_atr: float = 1.0,
        swing_bars: int = 20,
        **kwargs: Any,
    ) -> None:
        super().__init__(strategy_id=strategy_id, **kwargs)
        self.sweep_window = sweep_window
        self.max_sweep_atr = Decimal(str(max_sweep_atr))
        self.swing_bars = swing_bars

    def evaluate(self, ctx: StrategyContext) -> SetupCandidate | None:
        prepared = self.prepare(ctx, min_m3=40)
        if prepared is None:
            return None
        m15, m5, m3 = prepared
        n = len(m3)
        atrs: tuple[Decimal, Decimal] | None = None
        start = n - self.sweep_window

        for direction in ("BUY", "SELL"):
            for kind, level in key_levels(m15, ctx.now_utc, direction, self.swing_bars):  # type: ignore[arg-type]
                # The level must have been intact before the sweep window
                before = m3[:start]
                if direction == "BUY" and before and min(b.low for b in before[-30:]) < level:
                    continue
                if direction == "SELL" and before and max(b.high for b in before[-30:]) > level:
                    continue
                hit = sweep_and_reclaim(m3, start, level, direction)  # type: ignore[arg-type]
                if hit is None:
                    continue
                _ext_idx, ext_price = hit
                if atrs is None:
                    atrs = self.atrs(m3, m5)
                    if atrs is None:
                        return None
                atr3, atr5 = atrs
                depth = (level - ext_price) if direction == "BUY" else (ext_price - level)
                if depth <= 0 or depth > atr5 * self.max_sweep_atr:
                    continue
                cand = self._build(
                    ctx, m15, m5, m3, atr3, atr5, direction, kind, level, ext_price, depth  # type: ignore[arg-type]
                )
                if cand is not None:
                    return cand
        return None

    def _build(
        self,
        ctx: StrategyContext,
        m15: list[CandleBar],
        m5: list[CandleBar],
        m3: list[CandleBar],
        atr3: Decimal,
        atr5: Decimal,
        direction: Direction,
        kind: str,
        level: Decimal,
        ext_price: Decimal,
        depth: Decimal,
    ) -> SetupCandidate | None:
        bias, bias_info = self.m15_bias(m15)
        if bias is not None and bias != direction:
            return None
        score, reasons, flags = self.common_confluence(ctx, m3, direction, atr3, bias)
        score += LEVEL_WEIGHT.get(kind, 1)
        label = {
            "PD": "previous-day " + ("low" if direction == "BUY" else "high"),
            "ASIA": "Asian-session " + ("low" if direction == "BUY" else "high"),
            "M15_SWING": "M15 swing " + ("low" if direction == "BUY" else "high"),
        }[kind]
        reasons = [
            f"Turtle Soup {direction}: false breakout of {label} {level}",
            f"Swept {depth} beyond the level then reclaimed on M3 close",
            *reasons,
        ]
        day = utc(ctx.now_utc).strftime("%Y-%m-%d")
        return self.finalize(
            ctx=ctx,
            m3=m3,
            m5=m5,
            direction=direction,
            extreme=ext_price,
            atr3=atr3,
            atr5=atr5,
            score=score,
            reasons=reasons,
            invalidation=[
                f"M3 close back beyond {level} (breakout resumes)",
                f"Price trades through sweep extreme {ext_price}",
            ],
            indicators={
                "m15Bias": bias_info,
                "turtleSoup": {
                    "levelType": kind,
                    "level": str(level),
                    "sweepExtreme": str(ext_price),
                    "sweepDepth": str(depth),
                    **flags,
                },
            },
            setup_key=f"{self.strategy_id}:{ctx.symbol}:{kind}:{level}:{day}:{direction}",
        )
