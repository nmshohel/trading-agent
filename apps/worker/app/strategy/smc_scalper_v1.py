"""SMC multi-timeframe scalper (M15 bias -> M5 POI/liquidity -> M3 CHoCH entry).

Pipeline (all on CLOSED candles, MARKET orders only):

1. M15 BIAS     close > EMA50 > EMA200 with rising EMA50 (BUY) — mirror for SELL.
                No clear bias -> no trade.
2. M5 SETUP     The current pullback (last N M5 bars) taps a FRESH (unmitigated)
                Order Block or Fair Value Gap in the bias direction, inside the
                discount (BUY) / premium (SELL) half of the recent M5 dealing range.
                A liquidity sweep / shakeout of prior M5 lows/highs adds confluence.
3. M3 TRIGGER   After the pullback extreme forms at the POI, the LAST closed M3
                candle is the first to close beyond the most recent M3 swing
                (Change of Character). Entry at market on that candle close.
4. RISK         SL beyond the M3 pullback extreme + ATR buffer (+ spread for SELL),
                clamped to a sane ATR range. TP = fixed reward:risk. Trades with no
                room to the opposing M5 liquidity, or with spread eating >25% of the
                risk, are skipped.
5. QUALITY      Confluence score -> grade (A+/A/B). Below min_score -> skip.
                One trade per POI zone (zone-level dedup key).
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
from app.market.indicators import compute_indicator_frame
from app.market.smc import (
    PoiZone,
    body_ratio,
    detect_fvg_zones,
    detect_liquidity_sweep_and_shakeout,
    detect_order_blocks,
)
from app.mt5.market_data import CandleBar
from app.strategy.base import BaseStrategy
from app.strategy.signal import SetupCandidate, StrategyContext, build_dedup_key

Direction = Literal["BUY", "SELL"]

STRATEGY_NAME = "smc_scalper_v1"
M3_SECONDS = 180


def _utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def _quantize(value: Decimal, digits: int, rounding: str = ROUND_HALF_UP) -> Decimal:
    return value.quantize(Decimal("1").scaleb(-digits), rounding=rounding)


def _fractal_high_indices(bars: list[CandleBar], start: int, end: int) -> list[int]:
    """Confirmed 3-bar swing highs with index in [start, end) (needs bar i+1 < len)."""
    out: list[int] = []
    for i in range(max(1, start), min(end, len(bars) - 1)):
        if bars[i].high >= bars[i - 1].high and bars[i].high >= bars[i + 1].high:
            out.append(i)
    return out


def _fractal_low_indices(bars: list[CandleBar], start: int, end: int) -> list[int]:
    out: list[int] = []
    for i in range(max(1, start), min(end, len(bars) - 1)):
        if bars[i].low <= bars[i - 1].low and bars[i].low <= bars[i + 1].low:
            out.append(i)
    return out


def _zone_untouched(
    bars: list[CandleBar], zone: PoiZone, from_idx: int, to_idx: int
) -> bool:
    """True if price never traded into the zone between formation and the pullback."""
    first = zone.bar_index + 2
    if first >= to_idx:
        return True
    window = bars[max(first, from_idx) : to_idx]
    if zone.direction == "BUY":
        return all(b.low > zone.high for b in window)
    return all(b.high < zone.low for b in window)


class SmcScalperV1Strategy(BaseStrategy):
    """Professional SMC scalper for Gold, Silver and Bitcoin (M15/M5 analysis, M3 entry)."""

    def __init__(
        self,
        *,
        strategy_id: str = STRATEGY_NAME,
        version: str = "1.0.0",
        ema_fast: int = 21,
        ema_mid: int = 50,
        ema_slow: int = 200,
        bias_slope_bars: int = 6,
        atr_period: int = 14,
        rsi_period: int = 14,
        m5_pullback_bars: int = 6,
        m5_range_bars: int = 48,
        poi_lookback: int = 48,
        poi_tolerance_atr: float = 0.15,
        m3_trigger_lookback: int = 12,
        choch_lookback: int = 10,
        sl_buffer_atr: float = 0.30,
        min_sl_atr_m3: float = 0.80,
        max_sl_atr_m5: float = 2.00,
        max_spread_to_risk: float = 0.25,
        min_room_r: float = 1.0,
        discount_level: float = 0.5,
        target_reward_risk: float = 2.0,
        min_score: int = 4,
        price_digits: int = 2,
    ) -> None:
        self.strategy_id = strategy_id
        self.name = STRATEGY_NAME
        self.version = version
        self.ema_fast = ema_fast
        self.ema_mid = ema_mid
        self.ema_slow = ema_slow
        self.bias_slope_bars = bias_slope_bars
        self.atr_period = atr_period
        self.rsi_period = rsi_period
        self.m5_pullback_bars = m5_pullback_bars
        self.m5_range_bars = m5_range_bars
        self.poi_lookback = poi_lookback
        self.poi_tolerance_atr = Decimal(str(poi_tolerance_atr))
        self.m3_trigger_lookback = m3_trigger_lookback
        self.choch_lookback = choch_lookback
        self.sl_buffer_atr = Decimal(str(sl_buffer_atr))
        self.min_sl_atr_m3 = Decimal(str(min_sl_atr_m3))
        self.max_sl_atr_m5 = Decimal(str(max_sl_atr_m5))
        self.max_spread_to_risk = Decimal(str(max_spread_to_risk))
        self.min_room_r = Decimal(str(min_room_r))
        # BUY pullback must reach the lower `discount_level` fraction of the M5 range
        # (0.5 = classic equilibrium; 0.618 allows shallower, OTE-style pullbacks)
        self.discount_level = Decimal(str(discount_level))
        self.target_reward_risk = Decimal(str(target_reward_risk))
        self.min_score = min_score
        self.price_digits = price_digits

    # ------------------------------------------------------------------ filters
    def _environment_ok(self, ctx: StrategyContext) -> bool:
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
        if ctx.cooldown_until is not None and _utc(ctx.now_utc) < _utc(ctx.cooldown_until):
            return False
        return True

    # --------------------------------------------------------------- M15 bias
    def _m15_bias(self, m15: list[CandleBar]) -> tuple[Direction | None, dict[str, Any]]:
        df = compute_indicator_frame(
            m15,
            ema_fast=self.ema_fast,
            ema_mid=self.ema_mid,
            ema_slow=self.ema_slow,
            rsi_period=self.rsi_period,
            atr_period=self.atr_period,
        )
        if df.empty or len(df) <= self.bias_slope_bars:
            return None, {}
        last = df.iloc[-1]
        prior_mid = df["ema_mid"].iloc[-1 - self.bias_slope_bars]
        values = (last["close"], last["ema_mid"], last["ema_slow"], prior_mid, last["atr"])
        if any(v != v for v in values):  # NaN guard
            return None, {}
        close, ema_mid, ema_slow, prior_mid, atr = (float(v) for v in values)
        info = {
            "close": round(close, 5),
            "ema50": round(ema_mid, 5),
            "ema200": round(ema_slow, 5),
            "ema50Slope": round(ema_mid - prior_mid, 5),
            "atr": round(atr, 5),
        }
        if close > ema_mid > ema_slow and ema_mid > prior_mid:
            return "BUY", info
        if close < ema_mid < ema_slow and ema_mid < prior_mid:
            return "SELL", info
        return None, info

    # ----------------------------------------------------------- M5 POI setup
    def _find_tapped_poi(
        self,
        m5: list[CandleBar],
        direction: Direction,
        atr5: Decimal,
    ) -> tuple[PoiZone, list[str], int, Decimal] | None:
        pb_start = len(m5) - self.m5_pullback_bars
        pullback = m5[pb_start:]
        if direction == "BUY":
            rel = min(range(len(pullback)), key=lambda k: pullback[k].low)
            pb_extreme = pullback[rel].low
        else:
            rel = max(range(len(pullback)), key=lambda k: pullback[k].high)
            pb_extreme = pullback[rel].high
        pb_idx = pb_start + rel

        history = m5[:pb_start]
        zones: list[PoiZone] = detect_order_blocks(
            history, direction, atr5, lookback=self.poi_lookback
        ) + detect_fvg_zones(history, direction, lookback=self.poi_lookback)

        tol = atr5 * self.poi_tolerance_atr
        tapped: list[PoiZone] = []
        for zone in zones:
            if not (zone.low - tol <= pb_extreme <= zone.high + tol):
                continue
            if not _zone_untouched(m5, zone, 0, pb_start):
                continue
            # Invalidated if any pullback candle CLOSED through the far side of the zone
            if direction == "BUY" and any(b.close < zone.low - tol for b in pullback):
                continue
            if direction == "SELL" and any(b.close > zone.high + tol for b in pullback):
                continue
            tapped.append(zone)
        if not tapped:
            return None

        kinds = sorted({z.kind for z in tapped})
        # Prefer Order Blocks, then the most recently formed zone
        best = sorted(tapped, key=lambda z: (z.kind != "OB", -z.bar_index))[0]
        return best, kinds, pb_idx, pb_extreme

    # ------------------------------------------------------------ M3 trigger
    def _m3_choch(
        self, m3: list[CandleBar], direction: Direction
    ) -> tuple[int, Decimal, Decimal] | None:
        """Return (extreme_idx, extreme_price, broken_level) when the last bar is a fresh CHoCH."""
        n = len(m3)
        last = m3[-1]
        window_start = n - self.m3_trigger_lookback
        candidates = range(window_start, n - 1)
        if direction == "BUY":
            ext_idx = min(candidates, key=lambda k: m3[k].low)
            ext_price = m3[ext_idx].low
            highs = _fractal_high_indices(m3, ext_idx - self.choch_lookback, n - 1)
            if not highs:
                return None
            j = highs[-1]
            level = m3[j].high
            if last.close <= level:
                return None
            if any(b.close > level for b in m3[j + 1 : n - 1]):
                return None  # already broken earlier: not a fresh CHoCH
            return ext_idx, ext_price, level

        ext_idx = max(candidates, key=lambda k: m3[k].high)
        ext_price = m3[ext_idx].high
        lows = _fractal_low_indices(m3, ext_idx - self.choch_lookback, n - 1)
        if not lows:
            return None
        j = lows[-1]
        level = m3[j].low
        if last.close >= level:
            return None
        if any(b.close < level for b in m3[j + 1 : n - 1]):
            return None
        return ext_idx, ext_price, level

    # ----------------------------------------------------------------- main
    def evaluate(self, ctx: StrategyContext) -> SetupCandidate | None:
        if not self._environment_ok(ctx):
            return None

        m15 = sorted(ctx.m15_bars, key=lambda b: b.candle_time)
        m5 = sorted(ctx.m5_bars, key=lambda b: b.candle_time)
        m3 = sorted(ctx.m3_bars, key=lambda b: b.candle_time)
        if (
            len(m15) < self.ema_slow + self.bias_slope_bars
            or len(m5) < max(self.m5_range_bars, self.poi_lookback) + self.m5_pullback_bars
            or len(m3) < self.m3_trigger_lookback + self.choch_lookback + 20
        ):
            return None

        # Stale-data guard: the trigger candle must have closed within the last ~2 minutes
        last3 = m3[-1]
        close_time = _utc(last3.candle_time) + timedelta(seconds=M3_SECONDS)
        if _utc(ctx.now_utc) - close_time > timedelta(seconds=120):
            return None

        # Cheap pre-filter: without a fresh M3 CHoCH in either direction there is
        # nothing to do, so skip the (heavier) indicator work entirely.
        choch_by_dir = {
            d: self._m3_choch(m3, d) for d in ("BUY", "SELL")  # type: ignore[arg-type]
        }
        if choch_by_dir["BUY"] is None and choch_by_dir["SELL"] is None:
            return None

        # 1. M15 bias
        direction, bias_info = self._m15_bias(m15)
        if direction is None:
            return None
        choch = choch_by_dir[direction]
        if choch is None:
            return None

        # Indicators on M5 / M3
        df5 = compute_indicator_frame(
            m5, ema_fast=self.ema_fast, ema_mid=self.ema_mid, ema_slow=self.ema_mid,
            rsi_period=self.rsi_period, atr_period=self.atr_period,
        )
        df3 = compute_indicator_frame(
            m3, ema_fast=self.ema_fast, ema_mid=self.ema_fast, ema_slow=self.ema_fast,
            rsi_period=self.rsi_period, atr_period=self.atr_period,
        )
        atr5_f = float(df5["atr"].iloc[-1])
        atr3_f = float(df3["atr"].iloc[-1])
        rsi5_f = float(df5["rsi"].iloc[-1])
        if atr5_f != atr5_f or atr3_f != atr3_f or atr5_f <= 0 or atr3_f <= 0:
            return None
        atr5 = Decimal(str(atr5_f))
        atr3 = Decimal(str(atr3_f))

        # 2. M5 POI tap inside discount/premium
        poi = self._find_tapped_poi(m5, direction, atr5)
        if poi is None:
            return None
        zone, zone_kinds, _pb_idx, pb_extreme = poi

        rng = m5[-self.m5_range_bars :]
        range_high = max(b.high for b in rng)
        range_low = min(b.low for b in rng)
        equilibrium = (range_high + range_low) / 2
        span = range_high - range_low
        if direction == "BUY" and pb_extreme > range_low + span * self.discount_level:
            return None
        if direction == "SELL" and pb_extreme < range_high - span * self.discount_level:
            return None

        zone_time = m5[zone.bar_index].candle_time
        poi_key = (
            f"{self.strategy_id}:{ctx.symbol}:POI:"
            f"{_utc(zone_time).strftime('%Y-%m-%dT%H:%M:%SZ')}:{direction}"
        )
        if poi_key in ctx.existing_dedup_keys:
            return None

        sweep, shakeout, eq_swept = detect_liquidity_sweep_and_shakeout(
            m5, direction, atr5, sweep_window=self.m5_pullback_bars, prior_lookback=24
        )

        # 3. M3 CHoCH trigger must originate from the POI
        _ext_idx, m3_extreme, choch_level = choch
        tol = atr5 * self.poi_tolerance_atr
        if direction == "BUY" and m3_extreme > zone.high + tol:
            return None
        if direction == "SELL" and m3_extreme < zone.low - tol:
            return None

        dedup_key = build_dedup_key(
            strategy_id=self.strategy_id,
            symbol=ctx.symbol,
            timeframe="M3",
            candle_time=last3.candle_time,
            direction=direction,
        )
        if dedup_key in ctx.existing_dedup_keys:
            return None

        # 4. Stops & targets
        spread = ctx.current_spread
        buffer = atr3 * self.sl_buffer_atr
        min_risk = atr3 * self.min_sl_atr_m3
        if direction == "BUY":
            entry = ctx.current_ask
            stop = m3_extreme - buffer
            if entry - stop < min_risk:
                stop = entry - min_risk
            stop = _quantize(stop, self.price_digits, ROUND_FLOOR)
            risk = entry - stop
        else:
            entry = ctx.current_bid
            stop = m3_extreme + buffer + spread
            if stop - entry < min_risk:
                stop = entry + min_risk
            stop = _quantize(stop, self.price_digits, ROUND_CEILING)
            risk = stop - entry
        if risk <= 0 or risk > atr5 * self.max_sl_atr_m5:
            return None
        if spread > risk * self.max_spread_to_risk:
            return None

        # Room to run: opposing M5 liquidity must be at least min_room_r away
        if direction == "BUY":
            room = range_high - entry
            take_profit = _quantize(entry + risk * self.target_reward_risk, self.price_digits)
        else:
            room = entry - range_low
            take_profit = _quantize(entry - risk * self.target_reward_risk, self.price_digits)
        if room < risk * self.min_room_r:
            return None
        reward_risk = (abs(take_profit - entry) / risk).quantize(Decimal("0.01"))

        # 5. Confluence score & grade
        score = 0
        reasons: list[str] = [
            f"M15 bias {direction}: price/EMA50/EMA200 aligned with rising slope"
            if direction == "BUY"
            else f"M15 bias {direction}: price/EMA50/EMA200 aligned with falling slope",
            f"M5 pullback into {'discount' if direction == 'BUY' else 'premium'} "
            f"tapped fresh {'+'.join(zone_kinds)} [{zone.low}-{zone.high}]",
            f"M3 CHoCH: closed beyond swing level {choch_level}",
        ]
        if "OB" in zone_kinds and "FVG" in zone_kinds:
            score += 3
        elif "OB" in zone_kinds:
            score += 2
        else:
            score += 1
        if sweep or shakeout:
            score += 2
            reasons.append(
                "M5 liquidity sweep "
                + ("of equal highs/lows " if eq_swept else "")
                + "before reversal"
            )
        disp_body = abs(last3.close - last3.open)
        bullish = last3.close > last3.open
        displacement = (
            (bullish if direction == "BUY" else not bullish)
            and body_ratio(last3) >= 0.5
            and disp_body >= atr3 * Decimal("0.5")
        )
        if displacement:
            score += 1
            reasons.append("M3 displacement candle on the break")
        vols = [float(b.volume) for b in m3[-21:-1]]
        avg_vol = sum(vols) / len(vols) if vols else 0.0
        vol_expansion = avg_vol > 0 and float(last3.volume) >= avg_vol * 1.2
        if vol_expansion:
            score += 1
            reasons.append("M3 tick-volume expansion on trigger")
        rsi_ok = (35.0 <= rsi5_f <= 68.0) if direction == "BUY" else (32.0 <= rsi5_f <= 65.0)
        if rsi_ok:
            score += 1
            reasons.append(f"M5 RSI {rsi5_f:.1f} leaves room for continuation")
        hour = _utc(ctx.now_utc).hour
        if 12 <= hour < 16:
            score += 1
            reasons.append("London/New York overlap liquidity window")

        if score < self.min_score:
            return None
        grade = "A+" if score >= 8 else "A" if score >= 6 else "B"
        reasons.insert(0, f"Setup grade {grade} (confluence score {score}/10)")

        invalidation = [
            f"M3 close beyond {m3_extreme} (POI failure)",
            f"M15 close back through EMA50 ({bias_info.get('ema50')}) against bias",
            "Spread widening beyond instrument limit before execution",
        ]

        indicators: dict[str, Any] = {
            "m15Bias": bias_info,
            "m5": {
                "atr": round(atr5_f, 5),
                "rsi": round(rsi5_f, 2),
                "rangeHigh": str(range_high),
                "rangeLow": str(range_low),
                "equilibrium": str(equilibrium),
                "pullbackExtreme": str(pb_extreme),
                "liquiditySweep": bool(sweep),
                "shakeout": bool(shakeout),
            },
            "m3": {
                "atr": round(atr3_f, 5),
                "chochLevel": str(choch_level),
                "triggerExtreme": str(m3_extreme),
                "displacement": displacement,
                "volumeExpansion": vol_expansion,
            },
            "poi": {
                "kinds": zone_kinds,
                "primary": zone.kind,
                "low": str(zone.low),
                "high": str(zone.high),
                "formedAt": _utc(zone_time).isoformat(),
            },
            "poiKey": poi_key,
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
            candle_time=last3.candle_time,
            entry_reference=entry,
            stop_loss=stop,
            take_profit=take_profit,
            reward_risk=reward_risk,
            dedup_key=dedup_key,
            deterministic_reasons=reasons,
            invalidation_rules=invalidation,
            indicators=indicators,
        )
