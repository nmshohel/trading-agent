"""ICT Killzone model: liquidity sweep -> M5 MSS + displacement -> FVG retrace entry.

The classic ICT intraday sequence, traded only inside the London / New York killzones:

1. Time     Now is inside a killzone (London 07-10 UTC, New York 12-15 UTC by default).
2. Bias     H1 market structure (last break of an H1 swing, built from M15) agrees with
            the trade; neutral structure is skipped when `require_bias` is on.
3. Sweep    Session liquidity was raided on M5: BUY needs a trade below the Asian low,
            the previous-day low or (NY only) the London low; the level was intact
            earlier today. The raid must not be deeper than `max_sweep_atr` x ATR(M5).
4. MSS      After the sweep extreme an M5 candle CLOSES above the last M5 swing high
            that formed before the extreme (market structure shift), and the move
            leaves a bullish M5 Fair Value Gap (displacement).
5. Entry    First M3 retrace into that FVG that closes back above the FVG low
            (or immediately on the MSS close when `entry_mode="mss"`).
6. Risk     SL beyond the sweep extreme (+ATR buffer). TP = the nearest opposing
            liquidity pool (Asian / London / previous-day high, H1 range high) that
            pays at least `target_reward_risk`, capped at `max_reward_risk`.
One trade per swept level per day. SELL mirrors everything.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from app.market.smc import PoiZone, detect_fvg_zones
from app.mt5.market_data import CandleBar
from app.strategy.mtf_base import Direction, MtfStrategyBase, iso_z, utc
from app.strategy.signal import SetupCandidate, StrategyContext

STRATEGY_NAME = "ict_killzone_v1"
M5 = timedelta(minutes=5)
LEVEL_WEIGHT = {"PD": 2, "ASIA": 1, "LONDON": 1, "SWING": 1}


# ----------------------------------------------------------------- helpers
def resample_h1(m15: list[CandleBar]) -> list[CandleBar]:
    """Aggregate M15 bars into H1 bars (incomplete last hour included)."""
    out: list[CandleBar] = []
    bucket: list[CandleBar] = []
    key: datetime | None = None
    for b in m15:
        t = utc(b.candle_time)
        k = t.replace(minute=0, second=0, microsecond=0)
        if key is not None and k != key and bucket:
            out.append(_merge(bucket, key))
            bucket = []
        key = k
        bucket.append(b)
    if bucket and key is not None:
        out.append(_merge(bucket, key))
    return out


def _merge(bucket: list[CandleBar], start: datetime) -> CandleBar:
    return CandleBar(
        symbol=bucket[0].symbol,
        timeframe="H1",
        candle_time=start,
        open=bucket[0].open,
        high=max(b.high for b in bucket),
        low=min(b.low for b in bucket),
        close=bucket[-1].close,
        volume=sum((b.volume for b in bucket), Decimal("0")),
    )


def structure_bias(bars: list[CandleBar], swing: int = 2) -> Direction | None:
    """Trend from the most recent break of structure (close beyond a confirmed fractal)."""
    trend: Direction | None = None
    last_high: Decimal | None = None
    last_low: Decimal | None = None
    n = len(bars)
    for i in range(n):
        # A fractal at j = i - swing is confirmed once bar i has closed
        j = i - swing
        if j >= swing:
            win = bars[j - swing : j + swing + 1]
            if bars[j].high == max(b.high for b in win):
                last_high = bars[j].high
            if bars[j].low == min(b.low for b in win):
                last_low = bars[j].low
        c = bars[i].close
        if last_high is not None and c > last_high:
            trend = "BUY"
            last_high = None
        elif last_low is not None and c < last_low:
            trend = "SELL"
            last_low = None
    return trend


def _day_start(now: datetime) -> datetime:
    n = utc(now)
    return datetime(n.year, n.month, n.day, tzinfo=UTC)


def session_levels(
    m15: list[CandleBar], now: datetime
) -> dict[str, tuple[Decimal, Decimal, datetime]]:
    """{kind: (low, high, level_formed_at)} for PD, ASIA and LONDON (when complete)."""
    day0 = _day_start(now)
    hour = utc(now).hour
    out: dict[str, tuple[Decimal, Decimal, datetime]] = {}
    prev = [b for b in m15 if day0 - timedelta(days=4) <= utc(b.candle_time) < day0]
    if prev:
        last_day = max(utc(b.candle_time).date() for b in prev)
        day = [b for b in prev if utc(b.candle_time).date() == last_day]
        out["PD"] = (min(b.low for b in day), max(b.high for b in day), day0)

    def window(h0: int, h1: int) -> list[CandleBar]:
        a, z = day0 + timedelta(hours=h0), day0 + timedelta(hours=h1)
        return [b for b in m15 if a <= utc(b.candle_time) < z]

    if hour >= 7:
        asia = window(0, 7)
        if len(asia) >= 16:
            out["ASIA"] = (
                min(b.low for b in asia),
                max(b.high for b in asia),
                day0 + timedelta(hours=7),
            )
    if hour >= 12:
        ldn = window(7, 12)
        if len(ldn) >= 12:
            out["LONDON"] = (
                min(b.low for b in ldn),
                max(b.high for b in ldn),
                day0 + timedelta(hours=12),
            )
    return out


def _fractal_high(bars: list[CandleBar], end: int, lookback: int) -> Decimal | None:
    for j in range(end - 2, max(1, end - lookback) - 1, -1):
        h = bars[j].high
        if j + 1 < len(bars) and h >= bars[j - 1].high and h >= bars[j + 1].high:
            return bars[j].high
    return None


def _fractal_low(bars: list[CandleBar], end: int, lookback: int) -> Decimal | None:
    for j in range(end - 2, max(1, end - lookback) - 1, -1):
        if j + 1 < len(bars) and bars[j].low <= bars[j - 1].low and bars[j].low <= bars[j + 1].low:
            return bars[j].low
    return None


# ----------------------------------------------------------------- strategy
class IctKillzoneV1Strategy(MtfStrategyBase):
    name = STRATEGY_NAME

    def __init__(
        self,
        *,
        strategy_id: str = STRATEGY_NAME,
        killzones: str = "7-10,12-15",
        require_bias: bool = True,
        sweep_window_m5: int = 24,
        max_sweep_atr: float = 2.5,
        mss_lookback_m5: int = 12,
        max_setup_age_m5: int = 12,
        entry_mode: Literal["fvg", "mss"] = "fvg",
        target_mode: Literal["liquidity", "fixed"] = "liquidity",
        max_reward_risk: float = 4.0,
        use_pd_level: bool = True,
        ote_min: float = 0.0,
        require_discount: bool = False,
        use_swing_level: bool = True,
        rejection_close: bool = True,
        symbols: list[str] | str | None = None,
        **kwargs: Any,
    ) -> None:
        kwargs.setdefault("max_sl_atr_m5", 3.0)
        kwargs.setdefault("sl_buffer_atr", 0.25)
        kwargs.setdefault("min_score", 2)
        super().__init__(strategy_id=strategy_id, **kwargs)
        self.killzones = self._parse_killzones(killzones)
        self.require_bias = bool(require_bias)
        self.sweep_window_m5 = int(sweep_window_m5)
        self.max_sweep_atr = Decimal(str(max_sweep_atr))
        self.mss_lookback_m5 = int(mss_lookback_m5)
        self.max_setup_age_m5 = int(max_setup_age_m5)
        self.entry_mode = entry_mode
        self.target_mode = target_mode
        self.max_reward_risk = Decimal(str(max_reward_risk))
        self.use_pd_level = bool(use_pd_level)
        # OTE: entry must sit at least this deep into the sweep->MSS leg (0 = off, ICT 0.62)
        self.ote_min = Decimal(str(ote_min))
        # Premium/discount: BUY only below the H1 24-bar range midpoint (SELL above)
        self.require_discount = bool(require_discount)
        # Also hunt intraday M15 swing liquidity (5h..1.5h old range extremes)
        self.use_swing_level = bool(use_swing_level)
        # Entry M3 candle must close in the trade direction (rejection of the FVG)
        self.rejection_close = bool(rejection_close)
        # Base-symbol prefixes this model trades (XAUUSD matches XAUUSDm / XAUUSDc).
        # None / empty -> every scanned symbol.
        if isinstance(symbols, str):
            symbols = [x for x in symbols.split(",")]
        self.symbols = tuple(x.strip().upper() for x in (symbols or []) if x.strip())

    def trades_symbol(self, symbol: str) -> bool:
        return not self.symbols or symbol.upper().startswith(self.symbols)

    @staticmethod
    def _parse_killzones(spec: str | list[tuple[int, int]]) -> list[tuple[int, int]]:
        if not isinstance(spec, str):
            return list(spec)
        zones: list[tuple[int, int]] = []
        for part in spec.split(","):
            a, _, b = part.strip().partition("-")
            if a and b:
                zones.append((int(a), int(b)))
        return zones

    def killzone(self, now: datetime) -> str | None:
        h = utc(now).hour
        for a, b in self.killzones:
            if a <= h < b:
                return "LONDON_KZ" if a < 12 else "NY_KZ"
        return None

    # ------------------------------------------------------------- evaluate
    def evaluate(self, ctx: StrategyContext) -> SetupCandidate | None:
        if not self.trades_symbol(ctx.symbol):
            return None
        kz = self.killzone(ctx.now_utc)
        if kz is None:
            return None
        prepared = self.prepare(ctx, min_m3=30, min_m5=60)
        if prepared is None:
            return None
        m15, m5, m3 = prepared
        levels = session_levels(m15, ctx.now_utc)
        if self.use_swing_level and len(m15) >= 30:
            swing = m15[-26:-6]
            levels["SWING"] = (
                min(b.low for b in swing),
                max(b.high for b in swing),
                utc(m15[-6].candle_time),
            )
        if not levels:
            return None
        h1 = resample_h1(m15)
        bias = structure_bias(h1[:-1]) if len(h1) > 10 else None
        if self.require_bias and bias is None:
            return None

        atrs: tuple[Decimal, Decimal] | None = None
        for direction in ("BUY", "SELL"):
            if bias is not None and bias != direction:
                continue
            setup = self._find_setup(ctx, m5, m3, levels, direction)  # type: ignore[arg-type]
            if setup is None:
                continue
            if atrs is None:
                atrs = self.atrs(m3, m5)
                if atrs is None:
                    return None
            cand = self._build(ctx, m15, h1, m5, m3, levels, bias, kz, atrs, direction, setup)  # type: ignore[arg-type]
            if cand is not None:
                return cand
        return None

    def _find_setup(
        self,
        ctx: StrategyContext,
        m5: list[CandleBar],
        m3: list[CandleBar],
        levels: dict[str, tuple[Decimal, Decimal, datetime]],
        direction: Direction,
    ) -> dict[str, Any] | None:
        n5 = len(m5)
        now = utc(ctx.now_utc)
        win_start = max(0, n5 - self.sweep_window_m5)
        for kind in ("PD", "LONDON", "ASIA", "SWING"):
            if kind not in levels or (kind == "PD" and not self.use_pd_level):
                continue
            low, high, formed = levels[kind]
            level = low if direction == "BUY" else high
            # First M5 bar after the level formed that trades through it
            since = [i for i in range(n5) if utc(m5[i].candle_time) >= formed]
            if not since:
                continue
            brk = next(
                (
                    i
                    for i in since
                    if (m5[i].low < level if direction == "BUY" else m5[i].high > level)
                ),
                None,
            )
            if brk is None or brk < win_start:
                continue  # never swept, or swept too long ago (stale)
            seg = range(brk, n5)
            if direction == "BUY":
                ext_i = min(seg, key=lambda k: m5[k].low)
                extreme = m5[ext_i].low
                ref = _fractal_high(m5, ext_i, self.mss_lookback_m5)
            else:
                ext_i = max(seg, key=lambda k: m5[k].high)
                extreme = m5[ext_i].high
                ref = _fractal_low(m5, ext_i, self.mss_lookback_m5)
            if ref is None:
                continue
            # MSS: first close beyond the pre-sweep swing after the extreme
            mss_i = next(
                (
                    k
                    for k in range(ext_i + 1, n5)
                    if (m5[k].close > ref if direction == "BUY" else m5[k].close < ref)
                ),
                None,
            )
            if mss_i is None or n5 - 1 - mss_i > self.max_setup_age_m5:
                continue
            # Displacement leg must leave an FVG between the extreme and the MSS (+1 bar)
            leg = m5[max(0, ext_i - 1) : min(n5, mss_i + 2)]
            fvgs = [
                z
                for z in detect_fvg_zones(leg, direction, lookback=len(leg))
                if (z.low > extreme if direction == "BUY" else z.high < extreme)
            ]
            if not fvgs:
                continue
            # Entry zone = union of the leg's FVGs; armed once the last one completed
            zone_low = min(z.low for z in fvgs)
            zone_high = max(z.high for z in fvgs)
            fvg_ready = max(
                utc(leg[min(z.bar_index + 1, len(leg) - 1)].candle_time) + M5 for z in fvgs
            )
            fvg = PoiZone(
                kind="FVG", direction=direction, low=zone_low, high=zone_high, bar_index=mss_i
            )
            if not self._entry_trigger(now, m5, m3, direction, mss_i, fvg, fvg_ready):
                continue
            if direction == "BUY":
                leg_end = max(b.high for b in m5[ext_i:])
            else:
                leg_end = min(b.low for b in m5[ext_i:])
            return {
                "legEnd": leg_end,
                "kind": kind,
                "level": level,
                "extreme": extreme,
                "extremeTime": m5[ext_i].candle_time,
                "mssRef": ref,
                "mssTime": m5[mss_i].candle_time,
                "fvgLow": fvg.low,
                "fvgHigh": fvg.high,
                "depth": (level - extreme) if direction == "BUY" else (extreme - level),
            }
        return None

    def _entry_trigger(
        self,
        now: datetime,
        m5: list[CandleBar],
        m3: list[CandleBar],
        direction: Direction,
        mss_i: int,
        fvg: PoiZone,
        fvg_ready: datetime,
    ) -> bool:
        last = m3[-1]
        if self.entry_mode == "mss":
            mss_close = utc(m5[mss_i].candle_time) + M5
            return mss_i == len(m5) - 1 and now - mss_close < timedelta(minutes=3)
        # FVG mode: the last M3 trades into the gap and closes back out in the trade
        # direction. The gap stays valid until an M3 CLOSES through its far side
        # (wicks into it are fine): an invalidated gap never triggers again.
        after = [b for b in m3 if utc(b.candle_time) >= fvg_ready]
        if not after or after[-1] is not last:
            return False
        prior = after[:-1]
        if direction == "BUY":
            if any(b.close < fvg.low for b in prior):
                return False
            ok = not self.rejection_close or last.close > last.open
            return last.low <= fvg.high and last.close > fvg.low and ok
        if any(b.close > fvg.high for b in prior):
            return False
        ok = not self.rejection_close or last.close < last.open
        return last.high >= fvg.low and last.close < fvg.high and ok

    # ---------------------------------------------------------------- build
    def _target(
        self,
        direction: Direction,
        entry: Decimal,
        risk: Decimal,
        levels: dict[str, tuple[Decimal, Decimal, datetime]],
        h1: list[CandleBar],
    ) -> tuple[Decimal | None, str]:
        min_r = self.target_reward_risk
        if self.target_mode == "fixed":
            return None, "fixed"
        pools: list[tuple[Decimal, str]] = []
        for kind, (lo, hi, _f) in levels.items():
            pools.append((hi if direction == "BUY" else lo, kind))
        rng = h1[-24:]
        if rng:
            pools.append(
                (max(b.high for b in rng), "H1_RANGE")
                if direction == "BUY"
                else (min(b.low for b in rng), "H1_RANGE")
            )
        rewards = sorted(
            ((p - entry) if direction == "BUY" else (entry - p), k) for p, k in pools
        )
        for reward, kind in rewards:
            if reward >= risk * min_r:
                capped = min(reward, risk * self.max_reward_risk)
                price = entry + capped if direction == "BUY" else entry - capped
                return price, kind if capped == reward else f"{kind}_CAPPED"
        return None, "none"

    def _build(
        self,
        ctx: StrategyContext,
        m15: list[CandleBar],
        h1: list[CandleBar],
        m5: list[CandleBar],
        m3: list[CandleBar],
        levels: dict[str, tuple[Decimal, Decimal, datetime]],
        bias: Direction | None,
        kz: str,
        atrs: tuple[Decimal, Decimal],
        direction: Direction,
        s: dict[str, Any],
    ) -> SetupCandidate | None:
        atr3, atr5 = atrs
        if s["depth"] <= 0 or s["depth"] > atr5 * self.max_sweep_atr:
            return None
        entry = ctx.current_ask if direction == "BUY" else ctx.current_bid
        buffer = atr3 * self.sl_buffer_atr
        if direction == "BUY":
            stop = s["extreme"] - buffer
        else:
            stop = s["extreme"] + buffer + ctx.current_spread
        leg = abs(s["legEnd"] - s["extreme"])
        retrace = abs(s["legEnd"] - entry) / leg if leg > 0 else Decimal("0")
        if self.ote_min > 0 and retrace < self.ote_min:
            return None
        rng = h1[-24:]
        mid = (max(b.high for b in rng) + min(b.low for b in rng)) / 2 if rng else entry
        in_discount = entry < mid if direction == "BUY" else entry > mid
        if self.require_discount and not in_discount:
            return None
        risk = max(abs(entry - stop), atr3 * self.min_sl_atr_m3)
        if risk <= 0:
            return None
        target, target_kind = self._target(direction, entry, risk, levels, h1)
        if self.target_mode == "liquidity" and target is None:
            return None

        score = 0
        reasons: list[str] = []
        if bias == direction:
            score += 2
            reasons.append(f"H1 market structure {'bullish' if direction == 'BUY' else 'bearish'}")
        score += LEVEL_WEIGHT.get(s["kind"], 1)
        if kz == "NY_KZ" or 12 <= utc(ctx.now_utc).hour < 16:
            score += 1
        if retrace >= Decimal("0.62"):
            score += 1
            reasons.append(f"OTE: entry {retrace:.0%} into the displacement leg")
        if in_discount:
            score += 1
            zone = "discount" if direction == "BUY" else "premium"
            reasons.append(f"Entry in {zone} of H1 range")
        side = "sell-side" if direction == "BUY" else "buy-side"
        label = {
            "PD": "previous-day",
            "ASIA": "Asian-session",
            "LONDON": "London-session",
            "SWING": "M15 swing",
        }[s["kind"]]
        reasons = [
            f"ICT {kz} {direction}: {side} liquidity raid of {label} "
            f"{'low' if direction == 'BUY' else 'high'} {s['level']}",
            f"M5 MSS: close through {s['mssRef']} after sweep extreme {s['extreme']}",
            f"Displacement FVG {s['fvgLow']}-{s['fvgHigh']} "
            + ("retraced and respected on M3" if self.entry_mode == "fvg" else "(MSS entry)"),
            f"Target: {target_kind} liquidity",
            *reasons,
        ]
        day = utc(ctx.now_utc).strftime("%Y-%m-%d")
        return self.finalize(
            ctx=ctx,
            m3=m3,
            m5=m5,
            direction=direction,
            extreme=s["extreme"],
            atr3=atr3,
            atr5=atr5,
            score=score,
            reasons=reasons,
            invalidation=[
                f"Price trades through sweep extreme {s['extreme']}",
                f"M5 close back through FVG low/high {s['fvgLow']}-{s['fvgHigh']}",
                "Killzone ends without follow-through",
            ],
            indicators={
                "ictKillzone": {
                    "killzone": kz,
                    "levelType": s["kind"],
                    "level": str(s["level"]),
                    "sweepExtreme": str(s["extreme"]),
                    "sweepTime": iso_z(s["extremeTime"]),
                    "mssRef": str(s["mssRef"]),
                    "mssTime": iso_z(s["mssTime"]),
                    "fvg": [str(s["fvgLow"]), str(s["fvgHigh"])],
                    "h1Bias": bias,
                    "target": target_kind,
                    "legRetrace": float(round(retrace, 3)),
                    "inDiscount": in_discount,
                },
            },
            setup_key=f"{self.strategy_id}:{ctx.symbol}:{s['kind']}:{day}:{direction}",
            target_price=target,
        )


# ----------------------------------------------------------------- presets
class IctKillzoneGold1RStrategy(IctKillzoneV1Strategy):
    """Model 1: Gold only, fixed 1R target (highest backtest win rate)."""

    name = "ict_killzone_gold_1r"

    def __init__(
        self,
        *,
        strategy_id: str = "ict_killzone_gold_1r",
        symbols: list[str] | str | None = ("XAUUSD",),  # type: ignore[assignment]
        target_mode: Literal["liquidity", "fixed"] = "fixed",
        target_reward_risk: float = 1.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            strategy_id=strategy_id,
            symbols=list(symbols) if isinstance(symbols, tuple) else symbols,
            target_mode=target_mode,
            target_reward_risk=target_reward_risk,
            **kwargs,
        )


class IctKillzone15RStrategy(IctKillzoneV1Strategy):
    """Model 2: every scanned symbol, fixed 1.5R target (most total R in backtest)."""

    name = "ict_killzone_1_5r"

    def __init__(
        self,
        *,
        strategy_id: str = "ict_killzone_1_5r",
        target_mode: Literal["liquidity", "fixed"] = "fixed",
        target_reward_risk: float = 1.5,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            strategy_id=strategy_id,
            target_mode=target_mode,
            target_reward_risk=target_reward_risk,
            **kwargs,
        )
