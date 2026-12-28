"""Ema-Smart-Strategy: trend pullback with a liquidity sweep and an M5 structure break.

Rules live in `app.strategy.ema_smart_rules` (shared with the backtest); this class turns
the newest M5 candle of the live window into a trade candidate. Specification:
docs/ema20-smart-pullback-strategy-requirements.md.
"""

from __future__ import annotations

from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any

import numpy as np

from app.market.instruments import resolve_instrument_profile
from app.mt5.market_data import CandleBar, SupportedTimeframe
from app.risk.strategy_limits import EMA_SMART, StrategyLimits, limits_for
from app.strategy.ema_smart_rules import (
    SECONDS,
    Frame,
    Setup,
    SmartParams,
    Timeframe,
    find_setups,
    prepare,
)
from app.strategy.mtf_base import MtfStrategyBase, iso_z, quantize, utc
from app.strategy.signal import SetupCandidate, StrategyContext, build_dedup_key

# Candles the worker fetches for this strategy, and the least it accepts
WINDOW: dict[SupportedTimeframe, int] = {"M5": 720, "M15": 600, "H1": 600, "H4": 600}
MIN_BARS: dict[Timeframe, int] = {"M5": 300, "M15": 400, "H1": 400, "H4": 400}
MAX_SIGNAL_AGE = 240  # seconds
FRIDAY_CLOSE_UTC = (20, 30)  # Gold: flat by then, 30 minutes before the weekend cutoff


def friday_flat_time(now: datetime) -> bool:
    """True from Friday 20:30 UTC until the end of that day."""
    t = utc(now)
    return t.weekday() == 4 and (t.hour, t.minute) >= FRIDAY_CLOSE_UTC


def to_frame(tf: Timeframe, bars: list[CandleBar]) -> Frame:
    b = sorted(bars, key=lambda x: x.candle_time)
    return Frame(
        tf,
        np.array([int(x.candle_time.timestamp()) for x in b], dtype=np.int64),
        *(np.array([float(getattr(x, k)) for x in b]) for k in ("open", "high", "low", "close")),
    )


def params_from(raw: dict[str, Any] | None, asset_class: str) -> SmartParams:
    """Defaults, overridden by the row's camelCase parameters, then by its
    `instruments.<GOLD|CRYPTO>` block."""
    known = {
        "".join(w if i == 0 else w.title() for i, w in enumerate(f.name.split("_"))): f.name
        for f in fields(SmartParams)
    }
    raw = raw or {}
    own = (raw.get("instruments") or {}).get(asset_class) or {}
    merged = {**raw, **own}
    return replace(SmartParams(), **{known[k]: v for k, v in merged.items() if k in known})


class EmaSmartStrategy(MtfStrategyBase):
    name = EMA_SMART
    limits: StrategyLimits | None = limits_for(EMA_SMART)

    def __init__(
        self,
        *,
        strategy_id: str = EMA_SMART,
        raw_parameters: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(strategy_id=strategy_id, **kwargs)
        self.raw_parameters = raw_parameters or {}

    def _setups(self, ctx: StrategyContext, p: SmartParams) -> tuple[list[Setup], Frame] | None:
        order: tuple[Timeframe, ...] = ("H4", "H1", "M15", "M5")
        if any(len(ctx.wide_bars.get(tf, [])) < MIN_BARS[tf] for tf in order):
            return None  # INSUFFICIENT_HISTORY
        frames = {tf: to_frame(tf, ctx.wide_bars[tf]) for tf in order}
        m5_end = int(frames["M5"].end[-1])
        # A higher timeframe more than one candle behind is missing data
        if any(m5_end - int(frames[tf].end[-1]) >= SECONDS[tf] for tf in order):
            return None
        return find_setups(prepare(*(frames[tf] for tf in order), p)), frames["M5"]

    def evaluate(self, ctx: StrategyContext) -> SetupCandidate | None:
        if not self.environment_ok(ctx):
            return None
        profile = resolve_instrument_profile(ctx.symbol)
        if profile.weekend_closed and friday_flat_time(ctx.now_utc):
            return None
        m5_bars = ctx.wide_bars.get("M5") or []
        if not m5_bars:
            return None
        last_close = utc(max(b.candle_time for b in m5_bars)) + timedelta(minutes=5)
        age = (utc(ctx.now_utc) - last_close).total_seconds()
        if age < 0 or age > MAX_SIGNAL_AGE:
            return None
        p = params_from(self.raw_parameters, profile.asset_class)
        found = self._setups(ctx, p)
        if found is None:
            return None
        setups, m5 = found
        for setup in reversed(setups):
            if setup.end != "OPEN" or not setup.entries:
                continue
            entry = setup.entries[-1]
            if entry.m5_index != len(m5) - 1:
                continue
            candidate = self._candidate(ctx, p, setup)
            if candidate is not None:
                return candidate
        return None

    def _candidate(
        self, ctx: StrategyContext, p: SmartParams, setup: Setup
    ) -> SetupCandidate | None:
        e = setup.entries[-1]
        buy = setup.side == 1
        direction = "BUY" if buy else "SELL"
        sweep_time = datetime.fromtimestamp(setup.sweep_time, UTC)
        key = build_dedup_key(  # one trade per sweep
            strategy_id=self.strategy_id, symbol=ctx.symbol, timeframe="M5",
            candle_time=sweep_time, direction=direction,  # type: ignore[arg-type]
        )
        if key in ctx.existing_dedup_keys:
            return None
        spread = ctx.current_spread
        base = Decimal(str(e.stop_base))
        if buy:
            price = ctx.current_ask
            stop = quantize(base, self.price_digits, ROUND_FLOOR)
            risk = price - stop
        else:
            price = ctx.current_bid
            stop = quantize(base + spread, self.price_digits, ROUND_CEILING)
            risk = stop - price
        if risk <= 0 or spread > risk * self.max_spread_to_risk:
            return None
        if risk > Decimal(str(p.max_stop_atr * e.atr)) + 2 * spread:
            return None  # price ran away from the stop since the candle closed
        reward = risk * Decimal(str(p.target_r))
        target = quantize(
            price + reward if buy else price - reward,
            self.price_digits, ROUND_CEILING if buy else ROUND_FLOOR,
        )
        ev = e.evidence
        word = "low" if buy else "high"
        return SetupCandidate(
            strategy_id=self.strategy_id,
            strategy_name=self.name,
            strategy_version=self.version,
            symbol=ctx.symbol,
            timeframe="M5",
            direction=direction,  # type: ignore[arg-type]
            candle_time=datetime.fromtimestamp(e.close_time - SECONDS["M5"], UTC),
            entry_reference=price,
            stop_loss=stop,
            take_profit=target,
            reward_risk=(abs(target - price) / risk).quantize(Decimal("0.01")),
            dedup_key=key,
            deterministic_reasons=[
                f"H4 and H1 trend aligned ({direction})",
                f"M15 swept the swing {word} {setup.sweep_level:.2f} at {iso_z(sweep_time)}",
                f"M5 {ev['structure'] or 'band'} break and close beyond the EMA20 band",
                f"M15 ADX {ev['adx']}, ATR ratio {ev['atrRatio']}",
                f"Protective SL beyond the sweep {word} at {stop}, TP at {p.target_r:g}R",
            ],
            invalidation_rules=[f"Price reaches protective SL {stop}"],
            indicators={
                **ev,
                "sweepTime": iso_z(sweep_time),
                "exitRule": "SL_TP",
                "grade": "A" if ev["score"] >= 85 else "B",
            },
        )
