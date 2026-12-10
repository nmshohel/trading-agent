"""SMC multi-symbol scalper: strategy pipeline, instrument profiles, exposure guards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.config import WorkerConfig
from app.market.instruments import (
    effective_deviation_points,
    effective_max_spread,
    resolve_instrument_profile,
)
from app.mt5.market_data import CandleBar
from app.risk.exposure import bot_exposures, correlated_blocked_directions
from app.strategy.signal import StrategyContext
from app.strategy.smc_scalper_v1 import SmcScalperV1Strategy

D = Decimal
SYMBOL = "XAUUSDc"
MIRROR_K = D("4200")


def _bar(
    tf: str, t: datetime, o: float, h: float, low: float, c: float, v: float = 100.0
) -> CandleBar:
    return CandleBar(
        symbol=SYMBOL,
        timeframe=tf,  # type: ignore[arg-type]
        candle_time=t,
        open=D(str(round(o, 2))),
        high=D(str(round(h, 2))),
        low=D(str(round(low, 2))),
        close=D(str(round(c, 2))),
        volume=D(str(v)),
    )


def _m15(end: datetime, slope: float = 0.45, n: int = 260) -> list[CandleBar]:
    bars = []
    for i in range(n):
        t = end - timedelta(minutes=15 * (n - 1 - i))
        c = 2000 + slope * i
        o = c - 0.3
        bars.append(_bar("M15", t, o, c + 0.5, o - 0.5, c))
    return bars


def _m5(end: datetime) -> list[CandleBar]:
    """Consolidation -> bullish OB + impulse (FVG) -> rally -> 6-bar pullback into OB."""
    raw: list[tuple[float, float, float, float]] = []
    for _ in range(160):  # consolidation around 2100
        o, c = 2100.0, 2100.5
        raw.append((o, c + 0.8, o - 0.8, c))
    raw.append((2100.5, 2101.3, 2098.2, 2099.0))  # 160: bearish OB candle
    raw.append((2099.0, 2105.4, 2098.8, 2105.0))  # 161: impulse (displacement)
    price = 2105.0
    for _ in range(32):  # 162..193 rally, never revisits the OB
        o, c = price, price + 0.25
        raw.append((o, c + 0.8, o - 0.8, c))
        price = c
    pullback = [(2113, 2111), (2111, 2109), (2109, 2107), (2107, 2105), (2105, 2103), (2103, 2102)]
    for o, c in pullback:
        raw.append((o, o + 0.8, c - 0.8, c))  # 194..199 pullback; last low 2101.2 taps OB
    n = len(raw)
    return [
        _bar("M5", end - timedelta(minutes=5 * (n - 1 - i)), o, h, low, c)
        for i, (o, h, low, c) in enumerate(raw)
    ]


def _m3(end: datetime, choch_close: float = 2104.0) -> list[CandleBar]:
    """Rally -> decline into POI (low 2101.2) -> lower-high fractal -> CHoCH close."""
    raw: list[tuple[float, float, float, float, float]] = []
    price = 2105.0
    for _ in range(100):
        o, c = price, price + 0.1
        raw.append((o, c + 0.4, o - 0.4, c, 100.0))
        price = c
    o = 2115.5
    for _ in range(15):  # 100..114 decline
        c = o - 0.9
        raw.append((o, o + 0.3, c - 0.3, c, 100.0))
        o = c
    raw.append((2102.0, 2102.2, 2101.2, 2101.6, 100.0))  # 115 extreme low at POI
    raw.append((2101.6, 2102.5, 2101.4, 2102.3, 100.0))  # 116
    raw.append((2102.3, 2103.1, 2102.1, 2102.9, 100.0))  # 117 swing high (fractal)
    raw.append((2102.9, 2103.0, 2102.3, 2102.5, 100.0))  # 118
    raw.append((2102.5, choch_close + 0.1, 2102.4, choch_close, 150.0))  # 119 CHoCH
    n = len(raw)
    return [
        _bar("M3", end - timedelta(minutes=3 * (n - 1 - i)), o, h, low, c, v)
        for i, (o, h, low, c, v) in enumerate(raw)
    ]


def _mirror(bars: list[CandleBar]) -> list[CandleBar]:
    return [
        b.model_copy(
            update={
                "open": MIRROR_K - b.open,
                "close": MIRROR_K - b.close,
                "high": MIRROR_K - b.low,
                "low": MIRROR_K - b.high,
            }
        )
        for b in bars
    ]


def _ctx(mirror: bool = False, **overrides: object) -> StrategyContext:
    m3_end = datetime(2026, 12, 9, 13, 6, tzinfo=UTC)  # Wednesday, London/NY overlap
    m15 = _m15(datetime(2026, 12, 9, 12, 45, tzinfo=UTC))
    m5 = _m5(datetime(2026, 12, 9, 13, 0, tzinfo=UTC))
    m3 = _m3(m3_end)
    bid, ask = D("2104.00"), D("2104.20")
    if mirror:
        m15, m5, m3 = _mirror(m15), _mirror(m5), _mirror(m3)
        bid, ask = MIRROR_K - ask, MIRROR_K - bid
    base: dict[str, object] = dict(
        symbol=SYMBOL,
        m15_bars=m15,
        m5_bars=m5,
        m3_bars=m3,
        current_bid=bid,
        current_ask=ask,
        max_spread=D("0.50"),
        now_utc=m3_end + timedelta(minutes=3, seconds=5),
    )
    base.update(overrides)
    return StrategyContext(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- strategy
def test_buy_setup_m15_bias_m5_ob_tap_m3_choch() -> None:
    cand = SmcScalperV1Strategy().evaluate(_ctx())
    assert cand is not None
    assert cand.direction == "BUY"
    assert cand.timeframe == "M3"
    assert cand.entry_reference == D("2104.20")
    # SL sits below the M3 POI extreme (2101.2) with an ATR buffer
    assert cand.stop_loss < D("2101.20")
    risk = cand.entry_reference - cand.stop_loss
    assert cand.take_profit == cand.entry_reference + risk * 2
    assert cand.reward_risk >= D("1.99")
    assert "OB" in cand.indicators["poi"]["kinds"]
    assert cand.indicators["grade"] in ("A+", "A", "B")
    assert cand.indicators["score"] >= 4
    assert cand.indicators["poiKey"].startswith("smc_scalper_v1:XAUUSDc:POI:")
    assert cand.deterministic_reasons[0].startswith("Setup grade")


def test_sell_setup_is_exact_mirror_of_buy() -> None:
    cand = SmcScalperV1Strategy().evaluate(_ctx(mirror=True))
    assert cand is not None
    assert cand.direction == "SELL"
    assert cand.entry_reference == MIRROR_K - D("2104.20")
    assert cand.stop_loss > MIRROR_K - D("2101.20")  # above the mirrored extreme
    assert cand.take_profit < cand.entry_reference


def test_no_trade_without_m15_bias() -> None:
    flat = _m15(datetime(2026, 12, 9, 12, 45, tzinfo=UTC), slope=0.0)
    assert SmcScalperV1Strategy().evaluate(_ctx(m15_bars=flat)) is None


def test_no_trade_without_m3_choch() -> None:
    m3 = _m3(datetime(2026, 12, 9, 13, 6, tzinfo=UTC), choch_close=2102.8)  # below 2103.1
    assert SmcScalperV1Strategy().evaluate(_ctx(m3_bars=m3)) is None


def test_no_trade_when_spread_too_wide() -> None:
    assert SmcScalperV1Strategy().evaluate(_ctx(current_ask=D("2104.90"))) is None


def test_no_trade_on_stale_m3_candle() -> None:
    late = datetime(2026, 12, 9, 13, 20, tzinfo=UTC)
    assert SmcScalperV1Strategy().evaluate(_ctx(now_utc=late)) is None


def test_one_trade_per_poi_zone() -> None:
    first = SmcScalperV1Strategy().evaluate(_ctx())
    assert first is not None
    again = _ctx(existing_dedup_keys={first.indicators["poiKey"]})
    assert SmcScalperV1Strategy().evaluate(again) is None


def test_mitigated_order_block_is_ignored() -> None:
    m5 = _m5(datetime(2026, 12, 9, 13, 0, tzinfo=UTC))
    # Price revisited the OB during the rally -> zone no longer fresh
    m5[175] = m5[175].model_copy(update={"low": D("2100.50")})
    m5[176] = m5[176].model_copy(update={"low": D("2100.50")})
    cand = SmcScalperV1Strategy().evaluate(_ctx(m5_bars=m5))
    assert cand is None or "OB" not in cand.indicators["poi"]["kinds"]


def _shift(bar: CandleBar, delta: timedelta) -> CandleBar:
    return bar.model_copy(update={"candle_time": bar.candle_time + delta})


def _shifted(delta: timedelta) -> dict[str, object]:
    base = _ctx()
    return {
        "m15_bars": [_shift(b, delta) for b in base.m15_bars],
        "m5_bars": [_shift(b, delta) for b in base.m5_bars],
        "m3_bars": [_shift(b, delta) for b in base.m3_bars],
        "now_utc": base.now_utc + delta,
    }


def test_outside_session_blocked_but_crypto_24h_allowed() -> None:
    asian = _shifted(timedelta(hours=-11))  # 02:09 UTC
    assert SmcScalperV1Strategy().evaluate(_ctx(**asian)) is None
    crypto = _ctx(allowed_sessions=["ALL"], **asian)
    assert SmcScalperV1Strategy().evaluate(crypto) is not None


def test_bitcoin_trades_on_weekend_when_profile_allows() -> None:
    saturday = _shifted(timedelta(days=3))
    assert SmcScalperV1Strategy().evaluate(_ctx(**saturday)) is None
    btc = _ctx(weekend_closed=False, allowed_sessions=["ALL"], **saturday)
    assert SmcScalperV1Strategy().evaluate(btc) is not None


# ------------------------------------------------------------------ instruments/config
def test_instrument_profiles_resolve_from_broker_suffixes() -> None:
    assert resolve_instrument_profile("XAUUSDc").asset_class == "GOLD"
    assert resolve_instrument_profile("XAUUSDm").asset_class == "GOLD"
    assert resolve_instrument_profile("XAGUSDc").asset_class == "SILVER"
    btc = resolve_instrument_profile("BTCUSDc")
    assert btc.asset_class == "CRYPTO"
    assert btc.weekend_closed is False and btc.enforce_rollover is False
    assert "ALL" in btc.allowed_sessions


def test_effective_spread_and_deviation() -> None:
    gold = resolve_instrument_profile("XAUUSDc")
    btc = resolve_instrument_profile("BTCUSDc")
    assert effective_max_spread(gold, D("0.50")) == D("0.50")
    assert effective_max_spread(btc, D("0.50")) == D("35.00")
    assert effective_deviation_points(gold, 30, D("0.001")) == 30
    # $25 drift on a 0.01-point BTC quote -> 2500 points
    assert effective_deviation_points(btc, 30, D("0.01")) == 2500


def test_config_symbol_list_dedupes_and_keeps_primary_first() -> None:
    cfg = WorkerConfig(
        worker_auth_token="x" * 32,
        mt5_account_login=1,
        mt5_account_server="Exness-MT5Trial",
        mt5_symbol="XAUUSDc",
        mt5_symbols="XAGUSDc, BTCUSDc,XAUUSDc,",
        _env_file=None,  # type: ignore[call-arg]
    )
    assert cfg.symbol_list == ["XAUUSDc", "XAGUSDc", "BTCUSDc"]


# ------------------------------------------------------------------------- exposure
def test_correlation_guard_blocks_same_direction_metals_only() -> None:
    positions = [
        SimpleNamespace(symbol="XAUUSDc", type=0, magic=260101),  # Gold BUY (bot)
        SimpleNamespace(symbol="BTCUSDc", type=1, magic=999),  # manual BTC SELL
    ]
    exposures = bot_exposures(positions, 260101)
    assert [e.symbol for e in exposures] == ["XAUUSDc"]
    assert correlated_blocked_directions("XAGUSDc", exposures) == {"BUY"}
    assert correlated_blocked_directions("BTCUSDc", exposures) == set()
    assert correlated_blocked_directions("XAUUSDc", exposures) == set()
