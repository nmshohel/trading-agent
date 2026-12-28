"""Ema-Smart-Strategy in the worker: signal, own limits, priority, guards, execution."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import app.jobs.strategy_guards as guards_mod
import app.main as main_mod
from app.api_client import WorkerApiClient
from app.jobs.indicator_exit import IndicatorExitTracker
from app.jobs.market_scan import run_market_scan
from app.jobs.strategy_guards import StrategyGuards, hypothetical_r, resolve_blocked_signals
from app.mt5.client import MT5Client
from app.mt5.execution import execute_approved_proposal, proposal_comment
from app.mt5.market_data import CandleBar, LiveQuote
from app.queue.locks import ExecutionLockManager
from app.risk.strategy_limits import EMA_SMART, limit_reached, limits_for
from app.strategy.ema_smart import WINDOW, EmaSmartStrategy, friday_flat_time, params_from
from app.strategy.ema_smart_rules import SECONDS, Entry, Frame, Setup
from app.strategy.registry import MULTI_SYMBOL_STRATEGIES, build_multi_symbol_strategy
from app.strategy.signal import StrategyContext
from tests.test_ema_smart_rules import LOOSE, _cut, _market, _setups
from tests.test_multi_symbol_scan import (  # noqa: F401
    FakeApi,
    FakeClient,
    _config,
    _runtime,
    patched,
)
from tests.test_phase7_execution import FakeMT5Execution, FakeRedis, _cfg, _open_cmd

LIMITS = limits_for(EMA_SMART)
assert LIMITS is not None


def _bars(f: Frame) -> list[CandleBar]:
    return [
        CandleBar(
            symbol="BTCUSDm", timeframe=f.tf, candle_time=datetime.fromtimestamp(int(t), UTC),
            open=Decimal(str(round(o, 2))), high=Decimal(str(round(h, 2))),
            low=Decimal(str(round(lo, 2))), close=Decimal(str(round(c, 2))), volume=Decimal("1"),
        )
        for t, o, h, lo, c in zip(f.time, f.open, f.high, f.low, f.close, strict=True)
    ]


@pytest.fixture(scope="module")
def signal() -> tuple[Setup, Entry, dict[str, list[CandleBar]]]:
    """The newest BUY of a synthetic market, and the candles the worker would hold then."""
    fr = _market(3)
    setup = [s for s in _setups(fr, LOOSE) if s.side == 1 and s.entries][-1]
    entry = setup.entries[0]
    wide = {tf: _bars(_cut(fr[tf], entry.close_time, n)) for tf, n in WINDOW.items()}
    return setup, entry, wide


def _ctx(sig: Any, *, late: int = 5, spread: str = "0.10", **kw: Any) -> StrategyContext:
    _, entry, wide = sig
    bid = Decimal(str(round(entry.close, 2)))
    values: dict[str, Any] = {
        "symbol": "BTCUSDm", "m15_bars": [], "wide_bars": wide, "current_bid": bid,
        "current_ask": bid + Decimal(spread), "current_spread": Decimal(spread),
        "max_spread": Decimal("35"),
        "now_utc": datetime.fromtimestamp(entry.close_time + late, UTC),
        "allowed_sessions": ["ALL"], "enforce_rollover": False, "weekend_closed": False,
    }
    return StrategyContext(**{**values, **kw})


def _strategy() -> EmaSmartStrategy:
    s = build_multi_symbol_strategy(EMA_SMART, strategy_id="s9", parameters={"adxMin": 0})
    assert isinstance(s, EmaSmartStrategy)
    return s


def test_builds_the_trade_from_the_newest_candle(signal: Any) -> None:
    setup, entry, _ = signal
    ctx = _ctx(signal)
    c = _strategy().evaluate(ctx)
    assert c is not None and c.direction == "BUY" and c.timeframe == "M5"
    assert c.stop_loss < Decimal(str(setup.sweep_extreme))
    assert abs(float(c.stop_loss) - entry.stop_base) < 0.06
    risk = c.entry_reference - c.stop_loss
    assert abs((c.take_profit - c.entry_reference) / risk - 2) < Decimal("0.01")
    assert c.indicators["sweepLevel"] == pytest.approx(setup.sweep_level, abs=0.01)
    # The same sweep is never traded twice
    assert _strategy().evaluate(_ctx(signal, existing_dedup_keys={c.dedup_key})) is None


def test_no_trade_when_late_expensive_or_without_history(signal: Any) -> None:
    s = _strategy()
    assert s.evaluate(_ctx(signal, late=241)) is None
    assert s.evaluate(_ctx(signal, spread="30")) is None
    wide = signal[2]
    assert s.evaluate(_ctx(signal, wide_bars={**wide, "H4": wide["H4"][-300:]})) is None
    assert s.evaluate(_ctx(signal, wide_bars={**wide, "H1": wide["H1"][:-1]})) is None
    assert s.evaluate(_ctx(signal, wide_bars={})) is None


def test_parameters_can_differ_per_instrument() -> None:
    raw = {"adxMin": 20, "unknown": 1, "instruments": {"CRYPTO": {"adxMin": 25}}}
    assert params_from(raw, "CRYPTO").adx_min == 25
    assert params_from(raw, "METALS").adx_min == 20
    assert params_from(None, "METALS").adx_min == 22


def test_gold_is_flat_from_friday_2030_utc() -> None:
    assert not friday_flat_time(datetime(2027, 1, 1, 20, 29, tzinfo=UTC))
    assert friday_flat_time(datetime(2027, 1, 1, 20, 30, tzinfo=UTC))
    assert not friday_flat_time(datetime(2026, 12, 31, 21, 0, tzinfo=UTC))


# -------------------------------------------------------------------- own limits
SNAP = {"startingEquity": "10000", "currentEquity": "10000", "isTripped": False}


def _stats(**kw: Any) -> dict[str, Any]:
    row = {"dayPnl": "0", "weekPnl": "0", "tradesToday": {}, "lossStreakToday": {}, **kw}
    return {
        "strategyStats": {"s9": row},
        "dailySnapshot": {**SNAP, "lossLimit": "10"},
        "weeklySnapshot": {**SNAP, "lossLimit": "20"},
    }


@pytest.mark.parametrize(
    ("runtime", "code"),
    [
        (_stats(), None),
        (_stats(dayPnl="-99", weekPnl="-399"), None),
        ({}, "STRATEGY_STATS_MISSING"),
        (_stats(tradesToday={"X": 3}), "STRATEGY_DAILY_TRADES"),
        (_stats(tradesToday={"Y": 3}), None),
        (_stats(lossStreakToday={"X": 3}), "STRATEGY_LOSS_STREAK"),
        (_stats(dayPnl="-100"), "STRATEGY_DAILY_LOSS"),
        (_stats(weekPnl="-400"), "STRATEGY_WEEKLY_LOSS"),
    ],
)
def test_own_limits(runtime: dict[str, Any], code: str | None) -> None:
    assert limit_reached(LIMITS, runtime, "s9", "X") == code


def test_loss_limits_without_risk_snapshots_use_the_balance() -> None:
    def runtime(day: str) -> dict[str, Any]:
        stats = _stats(dayPnl=day, weekPnl=day)["strategyStats"]
        return {"strategyStats": stats, "account": {"balance": "20000"}, "dailySnapshot": None}

    assert limit_reached(LIMITS, runtime("-199"), "s9", "X") is None
    assert limit_reached(LIMITS, runtime("-200"), "s9", "X") == "STRATEGY_DAILY_LOSS"


# ---------------------------------------------------------------- scan and priority
ROWS = [
    {"id": "s1", "name": "Ema-20-Low-High", "isActive": True, "parameters": {}},
    {"id": "s9", "name": EMA_SMART, "isActive": True, "parameters": {}},
]


def _scan(runtime: dict[str, Any], symbols: list[str]) -> int:
    return main_mod.run_multi_symbol_scan(
        client=FakeClient([]),  # type: ignore[arg-type]
        api=FakeApi(runtime),  # type: ignore[arg-type]
        config=_config(), offset_seconds=0, symbols=symbols, scanned_dedup_keys=set(),
        symbol_last_trade_at={}, now_utc=datetime(2026, 12, 9, 13, 0, tzinfo=UTC),
    )


def test_new_strategy_goes_first_and_the_other_is_only_recorded(
    patched: list[dict[str, Any]],  # noqa: F811
) -> None:
    assert MULTI_SYMBOL_STRATEGIES[0] == EMA_SMART
    _scan(_runtime(strategies=ROWS, **_stats()), ["XAUUSDc"])
    first, second = patched
    assert first["strategy"].name == EMA_SMART and first["block_reason"] is None
    assert first["risk_percent"] == Decimal("0.25") and first["wide_bars"]
    assert second["strategy"].name == "Ema-20-Low-High"
    assert second["block_reason"] == "PRIORITY"
    # Its own settings are untouched
    assert second["risk_percent"] == Decimal("0.50") and second["wide_bars"] is None


def test_without_a_signal_the_other_strategy_trades_as_before(
    patched: list[dict[str, Any]],  # noqa: F811
) -> None:
    _scan(_runtime(strategies=ROWS, **_stats()), ["BTCUSDc"])  # the fake never signals here
    assert [c["block_reason"] for c in patched] == [None, None]


def test_old_api_or_switched_off_keeps_the_new_strategy_out(
    patched: list[dict[str, Any]],  # noqa: F811
) -> None:
    _scan(_runtime(strategies=ROWS), ["BTCUSDc"])
    assert patched[0]["block_reason"] == "STRATEGY_STATS_MISSING"
    patched.clear()
    _scan(_runtime(strategies=[ROWS[0], {**ROWS[1], "isActive": False}]), ["BTCUSDc"])
    assert [c["strategy"].name for c in patched] == ["Ema-20-Low-High"]


class RecordingApi:
    def __init__(self, status: int | None = None, text: str = "") -> None:
        self.records: list[dict[str, Any]] = []
        self.proposals: list[dict[str, Any]] = []
        self.status, self.text = status, text

    def record_setup(self, payload: dict[str, Any]) -> None:
        self.records.append(payload)

    def send_event(self, **_kw: Any) -> None:
        pass

    def create_proposal(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.status is not None:
            req = httpx.Request("POST", "http://x")
            res = httpx.Response(self.status, text=self.text, request=req)
            raise httpx.HTTPStatusError("x", request=req, response=res)
        self.proposals.append(payload)
        return {"proposal": {"id": "p1", **payload}}


def _run(sig: Any, api: RecordingApi, keys: set[str], **kw: Any) -> Any:
    from app.ai.client import AiAnalyzer
    from app.mt5.account import verify_account
    from app.mt5.symbols import verify_symbol

    client = MT5Client(mt5_module=FakeMT5Execution())
    ctx = _ctx(sig)
    args: dict[str, Any] = {
        "client": client, "api": api, "strategy": _strategy(),
        "ai_analyzer": AiAnalyzer(
            api_key="", model="m", timeout_seconds=1, fallback_mode="DETERMINISTIC_ONLY"
        ),
        "account": verify_account(client, _cfg()),
        "broker_account_id": "acc",
        "symbol_specs": verify_symbol(client, "BTCUSDm"),
        "quote": LiveQuote(
            symbol="BTCUSDm", bid=ctx.current_bid, ask=ctx.current_ask,
            spread=ctx.current_spread, quote_time=ctx.now_utc,
        ),
        "m15_bars": sig[2]["M15"], "m5_bars": [], "m3_bars": [], "h1_bars": [],
        "wide_bars": sig[2], "now_utc": ctx.now_utc, "risk_percent": Decimal("0.25"),
        "min_reward_risk": Decimal("1.8"), "max_spread": Decimal("35"),
        "allowed_sessions": ["ALL"], "enforce_rollover": False, "weekend_closed": False,
        "existing_dedup_keys": keys,
    }
    return run_market_scan(**{**args, **kw})


def test_signal_is_sent_with_its_evidence(signal: Any) -> None:
    api = RecordingApi()
    assert _run(signal, api, set()) is not None
    assert api.proposals[0]["riskPercent"] and api.proposals[0]["timeframe"] == "M5"
    (rec,) = api.records
    assert rec["state"] == "SUBMITTED" and rec["proposalId"] == "p1"
    assert rec["evidence"]["structure"] in ("BOS", "CHOCH")
    json.dumps(rec)  # serialisable as sent


def test_blocked_signal_is_recorded_once_and_used_up(signal: Any) -> None:
    api, keys = RecordingApi(), set[str]()
    assert _run(signal, api, keys, block_reason="STRATEGY_DAILY_LOSS") is None
    assert _run(signal, api, keys) is None
    assert [r["reasonCodes"] for r in api.records] == [["STRATEGY_DAILY_LOSS"]]
    assert api.proposals == []


def test_open_position_blocks_and_api_limits_are_recorded(signal: Any) -> None:
    api = RecordingApi()
    assert _run(signal, api, set(), open_positions_count=1, max_open_positions=1) is None
    assert api.records[0]["state"] == "BLOCKED" and api.records[0]["reasonCodes"]
    for text, n in (("Daily max trades limit", 1), ("Proposal with this dedupKey exists", 0)):
        api = RecordingApi(409, text)
        with pytest.raises(httpx.HTTPStatusError):
            _run(signal, api, set())
        assert len(api.records) == n


def test_a_fault_in_the_new_strategy_does_not_stop_the_scan(
    signal: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any) -> None:
        raise ValueError("bug")

    monkeypatch.setattr(EmaSmartStrategy, "_setups", boom)
    assert _run(signal, RecordingApi(), set()) is None


# ---------------------------------------------------------------------- execution
@pytest.mark.parametrize(
    ("name", "proposed", "sent"),
    # 0.25% of 10000 over a 5.00 stop plus costs = 0.04 lots; 0.50% (Trading Settings) = 0.09
    [(EMA_SMART, "0.09", 0.04), (EMA_SMART, "0.02", 0.02), ("Ema-20-Low-High", "0.09", None)],
)
def test_order_uses_the_strategys_own_risk(name: str, proposed: str, sent: float | None) -> None:
    fake = FakeMT5Execution()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/runtime-state"):
            return httpx.Response(200, json={
                "account": {"id": "a"}, "blackouts": [],
                "settings": {"riskPercent": "0.50", "minRewardRisk": "2.00", "maxSpread": "0.50"},
            })
        if req.url.path.endswith("/claim"):
            return httpx.Response(200, json={"ok": True, "proposal": {
                "id": "prop_abc123", "strategyName": name, "symbol": "XAUUSDc",
                "direction": "BUY", "entry": "2650.20", "stopLoss": "2645.20",
                "takeProfit": "2660.20", "volume": proposed,
            }})
        return httpx.Response(200, json={"ok": True, "orderId": "o"})

    with httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler)) as raw:
        out = execute_approved_proposal(
            cmd=_open_cmd(), client=MT5Client(mt5_module=fake),
            api=WorkerApiClient("http://x", "secret_token_1234", client=raw),
            locks=ExecutionLockManager("redis://unused", redis_client=FakeRedis()),
            config=_cfg(), now_utc=datetime(2026, 11, 3, 13, 0, 2, tzinfo=UTC),
        )
    assert out.ok and out.strategy_name == name
    volume = fake.sent_requests[0]["volume"]
    assert volume == sent if sent is not None else volume > 0.05


# ------------------------------------------------------------------------- guards
FRIDAY = datetime(2027, 1, 1, 20, 31, tzinfo=UTC)


def _guard(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, *, strategy: str = EMA_SMART,
           symbol: str = "XAUUSDm", now: datetime = FRIDAY, sl: float = 2645.0) -> list[str]:
    closed: list[str] = []

    def fake_close(**kw: Any) -> tuple[bool, int, str]:
        closed.append(str(kw["pos"].symbol))
        return True, 10009, "1"

    monkeypatch.setattr(guards_mod, "close_at_market", fake_close)
    tracker = IndicatorExitTracker(tmp_path / "t.json")
    tracker.track(proposal_id="p1", strategy=strategy, symbol=symbol, direction="BUY")
    pos = SimpleNamespace(
        symbol=symbol, ticket=7, magic=260101, type=0, volume=0.05, price_open=2650.0, sl=sl,
        comment=proposal_comment("p1"),
    )
    StrategyGuards().run(
        client=MT5Client(mt5_module=FakeMT5Execution(positions=[pos])),
        api=RecordingApi(),  # type: ignore[arg-type]
        config=_cfg(), locks=ExecutionLockManager("redis://unused", redis_client=FakeRedis()),
        tracker=tracker, offset_seconds=0, now_utc=now,
    )
    return closed


def test_friday_close_only_for_gold_of_this_strategy(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _guard(tmp_path, monkeypatch) == ["XAUUSDm"]
    assert _guard(tmp_path, monkeypatch, symbol="BTCUSDm") == []
    assert _guard(tmp_path, monkeypatch, strategy="Ema-20-Low-High") == []
    assert _guard(tmp_path, monkeypatch, now=FRIDAY - timedelta(minutes=5)) == []


def test_fill_with_too_much_risk_is_closed(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    noon = FRIDAY.replace(hour=12)
    # 0.05 lots x 100 oz over 5.00 = 25 = 0.25%; over 8.00 = 40 = 0.40% of 10000
    assert _guard(tmp_path, monkeypatch, now=noon) == []
    assert _guard(tmp_path, monkeypatch, now=noon, sl=2642.0) == ["XAUUSDm"]


# ------------------------------------------------------- result of blocked signals
T0 = datetime(2026, 12, 30, 10, 0, tzinfo=UTC)


def _path(*hlo: tuple[float, float, float], start: datetime = T0) -> list[CandleBar]:
    return [
        CandleBar(
            symbol="XAUUSDm", timeframe="M5", candle_time=start + timedelta(minutes=5 * i),
            open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(lo)),
            close=Decimal(str(o)), volume=Decimal("1"),
        )
        for i, (h, lo, o) in enumerate(hlo)
    ]


def _r(direction: str, bars: list[CandleBar], friday: bool = True) -> Decimal | None:
    buy = direction == "BUY"
    return hypothetical_r(
        direction=direction, entry=Decimal(100), stop=Decimal(98 if buy else 102),
        target=Decimal(104 if buy else 96), spread=Decimal("0.5"), signal_close=T0, bars=bars,
        flat_on_friday=friday,
    )


def test_hypothetical_result() -> None:
    assert _r("BUY", _path((101, 99, 100), (104, 99, 100))) == 2
    assert _r("BUY", _path((104, 98, 100))) == -1  # both reached: the stop counts
    assert _r("BUY", _path((101, 97, 97))) == Decimal("-1.5")  # gap through the stop
    assert _r("BUY", _path((101, 99, 100))) is None
    assert _r("BUY", _path((104, 97, 100), start=T0 - timedelta(minutes=5))) is None
    # A SELL closes on the ask: bid + spread
    assert _r("SELL", _path((101.5, 99, 100))) == -1
    assert _r("SELL", _path((101, 95.8, 100))) is None
    assert _r("SELL", _path((101, 95.5, 100))) == 2
    late = datetime(2027, 1, 1, 20, 30, tzinfo=UTC)
    assert _r("BUY", _path((101, 99, 101), start=late)) == Decimal("0.5")
    assert _r("BUY", _path((101, 99, 101), start=late), friday=False) is None


def test_resolver_sends_only_finished_results(monkeypatch: pytest.MonkeyPatch) -> None:
    base = {
        "symbol": "XAUUSDm", "direction": "BUY", "entry": "100", "stopLoss": "98",
        "spread": "0.5", "signalCandleTime": "2026-12-30T09:55:00.000Z",
    }
    results: dict[str, str] = {}
    api = SimpleNamespace(
        get_unresolved_setups=lambda _s: [
            {**base, "id": "a", "takeProfit": "104"}, {**base, "id": "b", "takeProfit": "110"},
        ],
        set_setup_result=results.__setitem__,
    )
    monkeypatch.setattr(
        guards_mod, "fetch_closed_candles", lambda *_a: _path((101, 99, 100), (105, 99, 100))
    )
    done = resolve_blocked_signals(
        client=None, api=api, offset_seconds=0,  # type: ignore[arg-type]
        now_utc=T0 + timedelta(minutes=10),
    )
    assert done == 1 and results == {"a": "2.000"}


def test_signal_window_matches_the_timeframes() -> None:
    assert set(WINDOW) == set(SECONDS)
