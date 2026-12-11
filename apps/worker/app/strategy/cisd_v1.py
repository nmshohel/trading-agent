"""ICT Change in State of Delivery (CISD) — M15/M5 context, M3 entry.

Delivery = a run of consecutive same-direction candles. A bearish delivery leg into
a low is "invalidated" when price CLOSES above the OPEN of the first candle of that
run: the state of delivery has changed from sell-side to buy-side (mirror for SELL).

Rules (BUY; SELL mirrors):
1. Context  M15 trend is not bearish (aligned bias adds confluence).
2. Sweep    The delivery leg's low took sell-side liquidity: it undercut the lowest
            low of the prior `sweep_lookback` M3 bars, or M5 shows a liquidity sweep.
3. CISD     The last closed M3 candle is the FIRST to close above the open of the
            first bearish candle in the run (run length >= `min_run`).
4. Risk     SL beyond the leg's extreme (+ATR buffer), TP = 2R with room to run.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.market.smc import detect_liquidity_sweep_and_shakeout
from app.mt5.market_data import CandleBar
from app.strategy.mtf_base import Direction, MtfStrategyBase, iso_z
from app.strategy.signal import SetupCandidate, StrategyContext

STRATEGY_NAME = "cisd_v1"


def _is_bear(b: CandleBar) -> bool:
    return b.close < b.open


def _is_bull(b: CandleBar) -> bool:
    return b.close > b.open


class CisdV1Strategy(MtfStrategyBase):
    name = STRATEGY_NAME

    def __init__(
        self,
        *,
        strategy_id: str = STRATEGY_NAME,
        trigger_lookback: int = 12,
        min_run: int = 2,
        sweep_lookback: int = 30,
        require_bias: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(strategy_id=strategy_id, **kwargs)
        # True: trade only with an aligned M15 trend (neutral bias is skipped too).
        self.require_bias = bool(require_bias)
        self.trigger_lookback = trigger_lookback
        self.min_run = min_run
        self.sweep_lookback = sweep_lookback

    def _cisd(
        self, m3: list[CandleBar], direction: Direction
    ) -> tuple[int, Decimal, int, int, Decimal] | None:
        """Return (extreme_idx, extreme_price, run_start, run_end, cisd_level) on a fresh CISD."""
        n = len(m3)
        window = range(max(1, n - self.trigger_lookback), n - 1)
        if not window:
            return None
        against = _is_bear if direction == "BUY" else _is_bull
        if direction == "BUY":
            ext = min(window, key=lambda k: m3[k].low)
            ext_price = m3[ext].low
        else:
            ext = max(window, key=lambda k: m3[k].high)
            ext_price = m3[ext].high

        end = ext if against(m3[ext]) else ext - 1
        start = end
        while start - 1 >= 0 and against(m3[start - 1]):
            start -= 1
        if end < 0 or not against(m3[end]) or end - start + 1 < self.min_run:
            return None
        level = m3[start].open

        last = m3[-1]
        if direction == "BUY":
            if last.close <= level or any(b.close > level for b in m3[end + 1 : n - 1]):
                return None
        else:
            if last.close >= level or any(b.close < level for b in m3[end + 1 : n - 1]):
                return None
        return ext, ext_price, start, end, level

    def evaluate(self, ctx: StrategyContext) -> SetupCandidate | None:
        prepared = self.prepare(ctx, min_m3=self.sweep_lookback + self.trigger_lookback + 5)
        if prepared is None:
            return None
        m15, m5, m3 = prepared

        found: tuple[Direction, tuple[int, Decimal, int, int, Decimal]] | None = None
        for direction in ("BUY", "SELL"):
            hit = self._cisd(m3, direction)  # type: ignore[arg-type]
            if hit is not None:
                found = (direction, hit)  # type: ignore[assignment]
                break
        if found is None:
            return None
        direction, (_ext, ext_price, start, end, level) = found
        atrs = self.atrs(m3, m5)
        if atrs is None:
            return None
        atr3, atr5 = atrs

        bias, bias_info = self.m15_bias(m15)
        if bias is not None and bias != direction:
            return None
        if self.require_bias and bias != direction:
            return None

        prior = m3[max(0, start - self.sweep_lookback) : start]
        if not prior:
            return None
        if direction == "BUY":
            m3_sweep = ext_price < min(b.low for b in prior)
        else:
            m3_sweep = ext_price > max(b.high for b in prior)
        m5_sweep, m5_shakeout, _ = detect_liquidity_sweep_and_shakeout(
            m5, direction, atr5, sweep_window=6, prior_lookback=24
        )
        if not (m3_sweep or m5_sweep or m5_shakeout):
            return None

        score, reasons, flags = self.common_confluence(ctx, m3, direction, atr3, bias)
        run_len = end - start + 1
        side = "sell-side" if direction == "BUY" else "buy-side"
        reasons = [
            f"CISD {direction}: M3 closed beyond delivery-leg open {level}",
            f"{side} liquidity taken at {ext_price}"
            + (" (M3 range extreme)" if m3_sweep else " (M5 sweep)"),
            *reasons,
        ]
        if m3_sweep and (m5_sweep or m5_shakeout):
            score += 1
            reasons.append("Sweep confirmed on both M3 and M5")
        if run_len >= 3:
            score += 1
            reasons.append(f"Strong {run_len}-candle delivery leg invalidated")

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
                f"M3 close back beyond {ext_price} (sweep extreme)",
                f"M3 close back through CISD level {level}",
            ],
            indicators={
                "m15Bias": bias_info,
                "cisd": {
                    "level": str(level),
                    "extreme": str(ext_price),
                    "runStart": iso_z(m3[start].candle_time),
                    "m3Sweep": m3_sweep,
                    "m5Sweep": bool(m5_sweep or m5_shakeout),
                    **flags,
                },
            },
            setup_key=(
                f"{self.strategy_id}:{ctx.symbol}:CISD:{iso_z(m3[start].candle_time)}:{direction}"
            ),
        )
