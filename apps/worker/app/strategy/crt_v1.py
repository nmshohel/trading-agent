"""Candle Range Theory (CRT) model — M15 range candle, M3 manipulation entry.

Model (BUY; SELL mirrors):
1. Range      The last CLOSED M15 candle is the CRT range (CRT high / CRT low). Its
              size must be meaningful: `min_range_atr`..`max_range_atr` x ATR(M15).
2. Manipulate During the next M15 period (seen through closed M3 candles) price
              sweeps BELOW the CRT low — by at most `max_sweep_frac` of the range —
              without having taken the CRT high first.
3. Reclaim    The last closed M3 candle is the FIRST close back inside, above the
              CRT low (the "turtle" back into range).
4. Target     Distribution to the opposite end: TP = CRT high. Trade only if that
              yields at least `target_reward_risk` R.
5. Context    M15 trend is not bearish (aligned bias adds confluence).
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from app.strategy.mtf_base import MtfStrategyBase, atr_of, iso_z, sweep_and_reclaim
from app.strategy.signal import SetupCandidate, StrategyContext

STRATEGY_NAME = "crt_v1"


class CrtV1Strategy(MtfStrategyBase):
    name = STRATEGY_NAME

    def __init__(
        self,
        *,
        strategy_id: str = STRATEGY_NAME,
        min_range_atr: float = 1.0,
        max_range_atr: float = 3.0,
        max_sweep_frac: float = 0.5,
        **kwargs: Any,
    ) -> None:
        super().__init__(strategy_id=strategy_id, **kwargs)
        self.min_range_atr = Decimal(str(min_range_atr))
        self.max_range_atr = Decimal(str(max_range_atr))
        self.max_sweep_frac = Decimal(str(max_sweep_frac))

    def evaluate(self, ctx: StrategyContext) -> SetupCandidate | None:
        prepared = self.prepare(ctx, min_m3=30)
        if prepared is None:
            return None
        m15, m5, m3 = prepared
        rc = m15[-1]  # CRT range candle (closed)
        crt_high, crt_low = rc.high, rc.low
        span = crt_high - crt_low

        period_start = rc.candle_time + timedelta(minutes=15)
        first = next((i for i, b in enumerate(m3) if b.candle_time >= period_start), None)
        if first is None:
            return None
        period = m3[first:]
        # Cheap pre-check: the last M3 bar must close back inside the range
        if not (crt_low < m3[-1].close < crt_high):
            return None
        if all(b.low >= crt_low for b in period) and all(b.high <= crt_high for b in period):
            return None

        atr15 = atr_of(m15[-(self.atr_period * 4) :], self.atr_period)
        atrs = self.atrs(m3, m5)
        if atr15 is None or atrs is None:
            return None
        atr3, atr5 = atrs
        if span < atr15 * self.min_range_atr or span > atr15 * self.max_range_atr:
            return None

        for direction in ("BUY", "SELL"):
            level = crt_low if direction == "BUY" else crt_high
            opposite = crt_high if direction == "BUY" else crt_low
            # The opposite side must not have been taken already in this period
            if direction == "BUY" and any(b.high > crt_high for b in period):
                continue
            if direction == "SELL" and any(b.low < crt_low for b in period):
                continue
            hit = sweep_and_reclaim(m3, first, level, direction)  # type: ignore[arg-type]
            if hit is None:
                continue
            _ext_idx, ext_price = hit
            depth = (level - ext_price) if direction == "BUY" else (ext_price - level)
            if depth <= 0 or depth > span * self.max_sweep_frac:
                continue

            bias, bias_info = self.m15_bias(m15)
            if bias is not None and bias != direction:
                continue
            score, reasons, flags = self.common_confluence(
                ctx, m3, direction, atr3, bias  # type: ignore[arg-type]
            )
            bearish_range = rc.close < rc.open
            manipulation_colour = bearish_range if direction == "BUY" else not bearish_range
            if manipulation_colour:
                score += 1
                reasons.append("Range candle closed against the trade (classic CRT setup)")
            side = "low" if direction == "BUY" else "high"
            reasons = [
                f"CRT {direction}: M15 range {crt_low}-{crt_high}, swept CRT {side} "
                f"by {depth} and closed back inside",
                f"Target: opposite CRT extreme {opposite}",
                *reasons,
            ]
            cand = self.finalize(
                ctx=ctx,
                m3=m3,
                m5=m5,
                direction=direction,  # type: ignore[arg-type]
                extreme=ext_price,
                atr3=atr3,
                atr5=atr5,
                score=score,
                reasons=reasons,
                invalidation=[
                    f"M3 close back beyond CRT {side} {level}",
                    f"Price trades through sweep extreme {ext_price}",
                ],
                indicators={
                    "m15Bias": bias_info,
                    "crt": {
                        "rangeCandle": iso_z(rc.candle_time),
                        "high": str(crt_high),
                        "low": str(crt_low),
                        "sweepExtreme": str(ext_price),
                        "sweepDepth": str(depth),
                        **flags,
                    },
                },
                setup_key=f"{self.strategy_id}:{ctx.symbol}:CRT:{iso_z(rc.candle_time)}:{direction}",
                target_price=opposite,
            )
            if cand is not None:
                return cand
        return None
