"""CISD, ICT Turtle Soup and CRT strategies + registry wiring."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.main import _select_strategy_rows
from app.mt5.market_data import CandleBar
from app.strategy.cisd_v1 import CisdV1Strategy
from app.strategy.crt_v1 import CrtV1Strategy
from app.strategy.mtf_base import sweep_and_reclaim
from app.strategy.registry import MULTI_SYMBOL_STRATEGIES, build_multi_symbol_strategy
from app.strategy.signal import StrategyContext
from app.strategy.turtle_soup_v1 import TurtleSoupV1Strategy

D = Decimal
SYMBOL = "XAUUSDm"
K = D("4200")  # mirror constant
M3_END = datetime(2026, 12, 9, 13, 6, tzinfo=UTC)  # Wednesday, London/NY overlap
M15_END = datetime(2026, 12, 9, 12, 45, tzinfo=UTC)


def _bar(
    tf: str, t: datetime, o: float, h: float, low: float, c: float, v: float = 100
) -> CandleBar:
    return CandleBar(
        symbol=SYMBOL, timeframe=tf, candle_time=t,  # type: ignore[arg-type]
        open=D(f"{o:.2f}"), high=D(f"{h:.2f}"), low=D(f"{low:.2f}"), close=D(f"{c:.2f}"),
        volume=D(str(v)),
    )


def _series(tf: str, minutes: int, end: datetime, raw: list[tuple]) -> list[CandleBar]:
    n = len(raw)
    return [
        _bar(tf, end - timedelta(minutes=minutes * (n - 1 - i)), *row)
        for i, row in enumerate(raw)
    ]


def _m15(wick: float = 0.5, n: int = 260) -> list[CandleBar]:
    raw = []
    for i in range(n):
        c = 2000 + 0.45 * i
        o = c - 0.3
        raw.append((o, c + wick, o - wick, c))
    return _series("M15", 15, M15_END, raw)


def _m5() -> list[CandleBar]:
    raw = [(2106.0, 2112.0, 2104.0, 2107.0) for _ in range(60)]
    return _series("M5", 5, datetime(2026, 12, 9, 13, 0, tzinfo=UTC), raw)


def _mirror(bars: list[CandleBar]) -> list[CandleBar]:
    return [
        b.model_copy(update={"open": K - b.open, "close": K - b.close,
                             "high": K - b.low, "low": K - b.high})
        for b in bars
    ]


def _ctx(m3: list[CandleBar], bid: str, *, m15: list[CandleBar] | None = None,
         mirror: bool = False, **over: object) -> StrategyContext:
    m15 = m15 or _m15()
    m5 = _m5()
    b, a = D(bid), D(bid) + D("0.20")
    if mirror:
        m15, m5, m3 = _mirror(m15), _mirror(m5), _mirror(m3)
        b, a = K - a, K - b
    base: dict[str, object] = dict(
        symbol=SYMBOL, m15_bars=m15, m5_bars=m5, m3_bars=m3, current_bid=b, current_ask=a,
        max_spread=D("0.50"), now_utc=M3_END + timedelta(minutes=3, seconds=5),
    )
    base.update(over)
    return StrategyContext(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- CISD
def _cisd_m3(last_close: float = 2105.6) -> list[CandleBar]:
    raw: list[tuple] = [(2105.0, 2105.8, 2104.7, 2105.3) for _ in range(60)]
    raw += [
        (2105.2, 2105.4, 2103.8, 2104.0),  # bearish delivery leg starts (CISD level = open)
        (2104.0, 2104.1, 2102.6, 2102.8),
        (2102.8, 2102.9, 2101.2, 2101.6),  # sweep extreme below prior lows
        (2101.6, 2102.4, 2101.5, 2102.2),
        (2102.2, last_close + 0.1, 2102.1, last_close, 150),  # CISD close above 2105.2
    ]
    return _series("M3", 3, M3_END, raw)


def test_cisd_buy_on_close_above_delivery_open() -> None:
    cand = CisdV1Strategy().evaluate(_ctx(_cisd_m3(), "2105.60"))
    assert cand is not None and cand.direction == "BUY"
    assert cand.strategy_name == "cisd_v1" and cand.timeframe == "M3"
    assert cand.indicators["cisd"]["level"] == "2105.20"
    assert cand.stop_loss < D("2101.20")
    assert cand.take_profit - cand.entry_reference == 2 * (cand.entry_reference - cand.stop_loss)
    assert cand.indicators["setupKey"].startswith("cisd_v1:XAUUSDm:CISD:")


def test_cisd_sell_mirror() -> None:
    cand = CisdV1Strategy().evaluate(_ctx(_cisd_m3(), "2105.60", mirror=True))
    assert cand is not None and cand.direction == "SELL"
    assert cand.stop_loss > K - D("2101.20")


def test_cisd_requires_close_beyond_level() -> None:
    assert CisdV1Strategy().evaluate(_ctx(_cisd_m3(last_close=2105.0), "2105.00")) is None


def test_cisd_blocked_against_m15_trend() -> None:
    # Mirror only the M3/M5 (SELL setup) while M15 stays bullish -> rejected
    m3 = _mirror(_cisd_m3())
    ctx = _ctx(m3, "2094.20")
    ctx.m5_bars = _mirror(_m5())
    assert CisdV1Strategy().evaluate(ctx) is None


# -------------------------------------------------------------------- Turtle Soup
def _turtle_m3(break_close: float = 2106.1) -> list[CandleBar]:
    raw: list[tuple] = [(2108.0, 2108.8, 2107.7, 2108.3) for _ in range(62)]
    raw += [
        (2107.5, 2107.6, 2106.6, 2106.8),
        (2106.8, 2106.9, 2105.8, break_close),  # trades below M15 swing low 2106.30
        (break_close, 2107.5, 2106.0, 2107.4, 150),  # first close back above -> trigger
    ]
    return _series("M3", 3, M3_END, raw)


def test_turtle_soup_buy_false_break_of_m15_swing_low() -> None:
    cand = TurtleSoupV1Strategy().evaluate(_ctx(_turtle_m3(), "2107.40"))
    assert cand is not None and cand.direction == "BUY"
    ts = cand.indicators["turtleSoup"]
    assert ts["levelType"] == "M15_SWING" and ts["level"] == "2106.30"
    assert ts["sweepExtreme"] == "2105.80"
    assert cand.stop_loss < D("2105.80")


def test_turtle_soup_sell_mirror() -> None:
    cand = TurtleSoupV1Strategy().evaluate(_ctx(_turtle_m3(), "2107.40", mirror=True))
    assert cand is not None and cand.direction == "SELL"


def test_turtle_soup_ignores_deep_real_breakout() -> None:
    m3 = _turtle_m3()
    m3[-2] = m3[-2].model_copy(update={"low": D("2090.00")})  # far beyond 1 x ATR(M5)
    assert TurtleSoupV1Strategy().evaluate(_ctx(m3, "2107.40")) is None


def test_turtle_soup_one_trade_per_level() -> None:
    first = TurtleSoupV1Strategy().evaluate(_ctx(_turtle_m3(), "2107.40"))
    assert first is not None
    again = _ctx(_turtle_m3(), "2107.40", existing_dedup_keys={first.indicators["setupKey"]})
    assert TurtleSoupV1Strategy().evaluate(again) is None


# ---------------------------------------------------------------------------- CRT
def _crt_m15() -> list[CandleBar]:
    bars = _m15(wick=2.5)
    bars[-1] = bars[-1].model_copy(
        update={"open": D("2110"), "high": D("2112"), "low": D("2105"), "close": D("2106")}
    )
    return bars


def _crt_m3() -> list[CandleBar]:
    raw: list[tuple] = [(2108.0, 2108.6, 2107.5, 2108.1) for _ in range(40)]
    raw += [
        (2106.0, 2106.5, 2105.3, 2105.6),  # 13:00 first bar of the next M15
        (2105.6, 2105.7, 2104.4, 2104.9),  # 13:03 sweeps CRT low 2105 and closes below
        (2104.9, 2106.4, 2104.8, 2106.3, 150),  # 13:06 closes back inside -> entry
    ]
    return _series("M3", 3, M3_END, raw)


def test_crt_buy_targets_opposite_range_extreme() -> None:
    cand = CrtV1Strategy().evaluate(_ctx(_crt_m3(), "2106.30", m15=_crt_m15()))
    assert cand is not None and cand.direction == "BUY"
    assert cand.take_profit == D("2112.00")  # CRT high
    assert cand.reward_risk >= D("2.00")
    assert cand.stop_loss < D("2104.40")
    assert cand.indicators["crt"]["low"] == "2105"


def test_crt_sell_mirror() -> None:
    cand = CrtV1Strategy().evaluate(
        _ctx(_crt_m3(), "2106.30", m15=_crt_m15(), mirror=True)
    )
    assert cand is not None and cand.direction == "SELL"
    assert cand.take_profit == K - D("2112.00")


def test_crt_skips_when_target_below_two_r() -> None:
    m15 = _crt_m15()
    m15[-1] = m15[-1].model_copy(update={"high": D("2109")})  # only ~1R to CRT high
    assert CrtV1Strategy().evaluate(_ctx(_crt_m3(), "2106.30", m15=m15)) is None


def test_crt_skips_if_opposite_side_already_taken() -> None:
    m3 = _crt_m3()
    m3[-3] = m3[-3].model_copy(update={"high": D("2112.50")})  # CRT high taken first
    assert CrtV1Strategy().evaluate(_ctx(m3, "2106.30", m15=_crt_m15())) is None


# ------------------------------------------------------------------ shared helpers
def test_sweep_and_reclaim_requires_first_close_back() -> None:
    m3 = _turtle_m3()
    assert sweep_and_reclaim(m3, len(m3) - 10, D("2106.30"), "BUY") == (len(m3) - 2, D("2105.80"))
    # An earlier close back above the level means the last bar is not the first reclaim
    m3[-2] = m3[-2].model_copy(update={"close": D("2106.50")})
    assert sweep_and_reclaim(m3, len(m3) - 10, D("2106.30"), "BUY") is None


def test_registry_builds_all_with_db_parameters() -> None:
    for name in MULTI_SYMBOL_STRATEGIES:
        strat = build_multi_symbol_strategy(
            name, strategy_id=f"db_{name}", parameters={"minScore": 5, "targetRewardRisk": 2.5},
            price_digits=3,
        )
        assert strat is not None and strat.name == name
        assert strat.strategy_id == f"db_{name}"
        assert strat.min_score == 5  # type: ignore[attr-defined]
    assert build_multi_symbol_strategy("unknown") is None


def test_scanner_runs_all_active_multi_symbol_strategies_in_priority_order() -> None:
    rows = [
        {"name": "crt_v1", "isActive": True},
        {"name": "xauusd_ew_v1", "isActive": True},
        {"name": "turtle_soup_v1", "isActive": False},
        {"name": "cisd_v1", "isActive": True},
        {"name": "smc_scalper_v1", "isActive": True},
    ]
    names = [r["name"] for r in _select_strategy_rows(rows, "BTCUSDm")]
    assert names == ["smc_scalper_v1", "cisd_v1", "crt_v1"]
    legacy_only = [{"name": "xauusd_ew_v1", "isActive": True}]
    assert _select_strategy_rows(legacy_only, "BTCUSDm") == []
    assert len(_select_strategy_rows(legacy_only, "XAUUSDm")) == 1
