"""ICT Killzone strategy: sweep -> M5 MSS -> FVG retrace entry, with mirrored SELL."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.mt5.market_data import CandleBar
from app.strategy.ict_killzone_v1 import (
    IctKillzone15RStrategy,
    IctKillzoneGold1RStrategy,
    IctKillzoneV1Strategy,
    resample_h1,
    session_levels,
    structure_bias,
)
from app.strategy.registry import MULTI_SYMBOL_STRATEGIES, build_multi_symbol_strategy
from app.strategy.signal import StrategyContext

D = Decimal
SYMBOL = "XAUUSDm"
K = D("4200")  # mirror constant
DAY0 = datetime(2026, 12, 9, tzinfo=UTC)  # Wednesday
NOW = DAY0 + timedelta(hours=8, seconds=5)  # London killzone, M3 07:57 just closed


def _bar(tf: str, t: datetime, o: float, h: float, low: float, c: float) -> CandleBar:
    return CandleBar(
        symbol=SYMBOL, timeframe=tf, candle_time=t,  # type: ignore[arg-type]
        open=D(f"{o:.2f}"), high=D(f"{h:.2f}"), low=D(f"{low:.2f}"), close=D(f"{c:.2f}"),
        volume=D("100"),
    )


def _m15() -> list[CandleBar]:
    """Three days of zig-zag uptrend, a previous-day spike high, then a flat Asian range."""
    bars: list[CandleBar] = []
    t = DAY0 - timedelta(days=3)
    prev = 2040.0
    i = 0
    while t < DAY0 - timedelta(hours=3):
        k = i % 16
        c = 2040 + 0.2 * i + (k if k < 8 else 16 - k) * 0.6
        bars.append(_bar("M15", t, prev, max(prev, c) + 0.2, min(prev, c) - 0.2, c))
        prev, t, i = c, t + timedelta(minutes=15), i + 1
    bars.append(_bar("M15", t, prev, 2125.0, prev - 0.2, 2102.0))  # PDH spike
    t += timedelta(minutes=15)
    while t < DAY0 + timedelta(hours=8):
        bars.append(_bar("M15", t, 2102.0, 2103.5, 2100.5, 2102.0))
        t += timedelta(minutes=15)
    return bars


def _m5() -> list[CandleBar]:
    flat = [(2102.0, 2103.0, 2101.0, 2102.0)] * 70
    setup = [
        (2102.0, 2103.2, 2101.8, 2103.0),  # 07:00
        (2103.0, 2103.4, 2102.4, 2102.6),  # 07:05 swing high 2103.4 (MSS reference)
        (2102.6, 2102.8, 2101.2, 2101.4),  # 07:10
        (2101.4, 2101.6, 2099.6, 2099.9),  # 07:15 trades below Asian low 2100.5
        (2099.9, 2100.2, 2099.0, 2099.5),  # 07:20 sweep extreme 2099.0
        (2099.5, 2101.0, 2099.4, 2100.9),  # 07:25
        (2100.9, 2103.2, 2100.8, 2103.0),  # 07:30 displacement
        (2103.0, 2104.6, 2102.9, 2104.4),  # 07:35 MSS close above 2103.4
        (2104.4, 2104.8, 2103.9, 2104.2),  # 07:40 -> FVG 2103.2-2103.9
        (2104.2, 2104.4, 2104.0, 2104.1),  # 07:45
        (2104.1, 2104.5, 2104.0, 2104.3),  # 07:50
        (2104.3, 2104.6, 2103.5, 2104.3),  # 07:55
    ]
    raw = flat + setup
    end = DAY0 + timedelta(hours=7, minutes=55)
    n = len(raw)
    return [_bar("M5", end - timedelta(minutes=5 * (n - 1 - i)), *r) for i, r in enumerate(raw)]


def _m3(tap: bool = True) -> list[CandleBar]:
    raw = [(2104.0, 2104.5, 2104.0, 2104.2)] * 39
    raw.append((2104.0, 2104.6, 2103.5, 2104.3) if tap else (2104.0, 2104.6, 2104.0, 2104.3))
    end = DAY0 + timedelta(hours=7, minutes=57)
    n = len(raw)
    return [_bar("M3", end - timedelta(minutes=3 * (n - 1 - i)), *r) for i, r in enumerate(raw)]


def _mirror(bars: list[CandleBar]) -> list[CandleBar]:
    return [
        b.model_copy(update={"open": K - b.open, "close": K - b.close,
                             "high": K - b.low, "low": K - b.high})
        for b in bars
    ]


def _ctx(*, mirror: bool = False, tap: bool = True, **over: object) -> StrategyContext:
    m15, m5, m3 = _m15(), _m5(), _m3(tap)
    bid, ask = D("2104.30"), D("2104.50")
    if mirror:
        m15, m5, m3 = _mirror(m15), _mirror(m5), _mirror(m3)
        bid, ask = K - ask, K - bid
    base: dict[str, object] = dict(
        symbol=SYMBOL, m15_bars=m15, m5_bars=m5, m3_bars=m3, current_bid=bid,
        current_ask=ask, max_spread=D("0.50"), now_utc=NOW,
    )
    base.update(over)
    return StrategyContext(**base)  # type: ignore[arg-type]


def _strategy(**kw: object) -> IctKillzoneV1Strategy:
    return IctKillzoneV1Strategy(max_sl_atr_m5=6.0, **kw)  # type: ignore[arg-type]


def test_helpers_levels_and_bias() -> None:
    m15 = _m15()
    levels = session_levels(m15, NOW)
    assert levels["ASIA"][:2] == (D("2100.50"), D("2103.50"))
    assert levels["PD"][1] == D("2125.00")
    assert "LONDON" not in levels  # only after 12:00 UTC
    h1 = resample_h1(m15)
    assert all(b.candle_time.minute == 0 for b in h1)
    assert structure_bias(h1[:-1]) == "BUY"
    assert structure_bias(resample_h1(_mirror(m15))[:-1]) == "SELL"


def test_buy_after_asian_low_sweep_mss_and_fvg_retrace() -> None:
    cand = _strategy().evaluate(_ctx())
    assert cand is not None
    assert cand.direction == "BUY"
    assert cand.stop_loss < D("2099.00")
    assert cand.take_profit == D("2125.00")  # previous-day high liquidity
    assert cand.reward_risk >= D("2")
    info = cand.indicators["ictKillzone"]
    assert info["levelType"] == "ASIA" and info["killzone"] == "LONDON_KZ"


def test_sell_is_mirror_of_buy() -> None:
    cand = _strategy().evaluate(_ctx(mirror=True))
    assert cand is not None
    assert cand.direction == "SELL"
    assert cand.stop_loss > K - D("2099.00")
    assert cand.take_profit == K - D("2125.00")


def test_no_trade_without_fvg_tap_or_outside_killzone() -> None:
    assert _strategy().evaluate(_ctx(tap=False)) is None
    late = NOW + timedelta(hours=3)  # 11:00 UTC: between killzones
    assert _strategy().evaluate(_ctx(now_utc=late)) is None


def test_counter_bias_setup_is_skipped() -> None:
    # Bullish sweep pattern under a bearish H1 structure must not trade
    bear_m15 = _mirror(_m15())
    assert _strategy().evaluate(_ctx(m15_bars=bear_m15)) is None


def test_fixed_target_mode_needs_room_to_run() -> None:
    # Fixed 2R ignores liquidity pools, so the recent M5 range must leave >= 1R of room:
    # here the M5 highs sit right above entry, so the setup is rejected.
    assert _strategy(target_mode="fixed").evaluate(_ctx()) is None


def test_registry_builds_from_db_params() -> None:
    assert "ict_killzone_v1" in MULTI_SYMBOL_STRATEGIES
    strat = build_multi_symbol_strategy(
        "ict_killzone_v1", parameters={"entryMode": "mss", "killzones": "8-10", "minScore": 3}
    )
    assert isinstance(strat, IctKillzoneV1Strategy)
    assert strat.entry_mode == "mss" and strat.killzones == [(8, 10)] and strat.min_score == 3


def test_model_presets_gold_1r_and_all_symbols_1_5r() -> None:
    gold = build_multi_symbol_strategy("ict_killzone_gold_1r", parameters={"maxSlAtrM5": 6.0})
    wide = build_multi_symbol_strategy("ict_killzone_1_5r", parameters={"maxSlAtrM5": 6.0})
    assert isinstance(gold, IctKillzoneGold1RStrategy)
    assert isinstance(wide, IctKillzone15RStrategy)
    assert gold.trades_symbol("XAUUSDm") and not gold.trades_symbol("XAGUSDm")
    assert wide.trades_symbol("EURUSDm")
    # Model 1 skips non-gold symbols entirely
    assert gold.evaluate(_ctx(symbol="XAGUSDm")) is None
    # Both fixed-R presets still need room to run in this fixture (see fixed-mode test)
    assert gold.target_mode == wide.target_mode == "fixed"
    assert (gold.target_reward_risk, wide.target_reward_risk) == (D("1.0"), D("1.5"))
    # DB parameters still override the preset defaults
    custom = build_multi_symbol_strategy(
        "ict_killzone_gold_1r", parameters={"symbols": ["XAUUSD", "XAGUSD"]}
    )
    assert isinstance(custom, IctKillzoneGold1RStrategy) and custom.trades_symbol("XAGUSDm")
