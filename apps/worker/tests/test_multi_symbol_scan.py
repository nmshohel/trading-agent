"""Wiring test for the multi-symbol M3 scanner in app.main."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

import app.main as main_mod
from app.config import WorkerConfig
from app.jobs.market_scan import run_market_scan as real_run_market_scan


class FakeApi:
    def __init__(self, runtime: dict[str, Any]) -> None:
        self.runtime = runtime

    def get_runtime_state(self) -> dict[str, Any]:
        return self.runtime


class FakeClient:
    def __init__(self, positions: list[Any]) -> None:
        self._positions = positions

    def positions_get(self, **_kwargs: Any) -> list[Any]:
        return list(self._positions)


def _config() -> WorkerConfig:
    return WorkerConfig(
        worker_auth_token="x" * 32,
        mt5_account_login=1,
        mt5_account_server="Exness-MT5Trial",
        mt5_symbol="XAUUSDc",
        mt5_symbols="XAGUSDc,BTCUSDc",
        _env_file=None,  # type: ignore[call-arg]
    )


@pytest.fixture()
def patched(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    sig = inspect.signature(real_run_market_scan)

    def fake_scan(**kwargs: Any) -> dict[str, Any] | None:
        sig.bind(**kwargs)  # fails loudly on any wiring/kwarg mismatch
        calls.append(kwargs)
        symbol = kwargs["symbol_specs"].symbol
        if symbol == "BTCUSDc":
            return None
        return {
            "proposal": {
                "id": f"p_{symbol}",
                "dedupKey": f"k_{symbol}",
                "direction": "BUY",
                "status": "APPROVED",
            },
            "poiKey": f"poi_{symbol}",
        }

    monkeypatch.setattr(main_mod, "run_market_scan", fake_scan)
    monkeypatch.setattr(main_mod, "verify_account", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(
        main_mod,
        "verify_symbol",
        lambda _c, sym: SimpleNamespace(symbol=sym, digits=2, point=Decimal("0.01")),
    )
    monkeypatch.setattr(
        main_mod,
        "fetch_live_tick",
        lambda *_a, **_k: SimpleNamespace(bid=Decimal("1"), ask=Decimal("1.1")),
    )
    bar = SimpleNamespace(candle_time=datetime(2026, 12, 9, 12, 57, tzinfo=UTC))
    monkeypatch.setattr(main_mod, "fetch_closed_candles", lambda *_a, **_k: [bar])
    return calls


def _runtime(**extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "account": {"id": "acc_1"},
        "strategies": [
            {"id": "s1", "name": "Ema-20-Low-High", "isActive": True, "parameters": {}},
            # A deleted strategy still listed by the API is ignored
            {"id": "s2", "name": "xauusd_ew_v1", "isActive": True, "parameters": {}},
        ],
        "settings": {
            "riskPercent": "0.50",
            "maxPositions": 3,
            "maxDailyTrades": 7,
            "maxSpread": "0.50",
        },
        "dailyTradesCount": 2,
        "dailyTradesBySymbol": {"XAUUSDc": 1, "XAGUSDc": 1},
    }
    base.update(extra)
    return base


def test_scans_all_symbols_with_instrument_profiles(patched: list[dict[str, Any]]) -> None:
    keys: set[str] = set()
    last_trade: dict[str, datetime] = {}
    created = main_mod.run_multi_symbol_scan(
        client=FakeClient([]),  # type: ignore[arg-type]
        api=FakeApi(_runtime()),  # type: ignore[arg-type]
        config=_config(),
        offset_seconds=0,
        symbols=["XAUUSDc", "XAGUSDc", "BTCUSDc"],
        scanned_dedup_keys=keys,
        symbol_last_trade_at=last_trade,
        now_utc=datetime(2026, 12, 9, 13, 0, tzinfo=UTC),
    )
    assert created == 2
    by_sym = {c["symbol_specs"].symbol: c for c in patched}
    assert set(by_sym) == {"XAUUSDc", "XAGUSDc", "BTCUSDc"}
    # Only registry strategies run (the unknown row is skipped)
    assert all(c["strategy"].name == "Ema-20-Low-High" for c in patched)

    gold, silver, btc = by_sym["XAUUSDc"], by_sym["XAGUSDc"], by_sym["BTCUSDc"]
    assert gold["max_spread"] == Decimal("0.50")
    assert btc["max_spread"] == Decimal("35.00")
    assert btc["weekend_closed"] is False and btc["allowed_sessions"] == ["ALL"]
    assert gold["max_open_positions"] == 3
    # Gold BUY created first -> Silver BUY is blocked by the METALS correlation guard
    assert gold["blocked_directions"] == set()
    assert silver["blocked_directions"] == {"BUY"}
    # Counters are advanced optimistically within the same cycle
    assert gold["daily_trades_count"] == 2
    assert silver["daily_trades_count"] == 3
    assert btc["daily_trades_count"] == 4
    assert silver["symbol_daily_trades_count"] == 1

    assert {"k_XAUUSDc", "poi_XAUUSDc", "k_XAGUSDc", "poi_XAGUSDc"} <= keys
    assert set(last_trade) == {"XAUUSDc", "XAGUSDc"}


def test_owner_settings_switch_instruments_off_and_pick_sessions(
    patched: list[dict[str, Any]],
) -> None:
    runtime = _runtime()
    runtime["settings"]["sessionWindows"] = {
        "instruments": {
            "GOLD": {"enabled": True, "sessions": ["ASIAN", "LONDON"]},
            "CRYPTO": {"enabled": False, "sessions": ["ALL"]},
        }
    }
    main_mod.run_multi_symbol_scan(
        client=FakeClient([]),  # type: ignore[arg-type]
        api=FakeApi(runtime),  # type: ignore[arg-type]
        config=_config(),
        offset_seconds=0,
        symbols=["XAUUSDc", "XAGUSDc", "BTCUSDc"],
        scanned_dedup_keys=set(),
        symbol_last_trade_at={},
        now_utc=datetime(2026, 12, 9, 13, 0, tzinfo=UTC),
    )
    by_sym = {c["symbol_specs"].symbol: c for c in patched}
    assert set(by_sym) == {"XAUUSDc", "XAGUSDc"}  # Bitcoin switched off
    assert by_sym["XAUUSDc"]["allowed_sessions"] == ["ASIAN", "LONDON"]
    assert by_sym["XAGUSDc"]["allowed_sessions"] == ["LONDON", "NEW_YORK"]  # default


def test_symbol_cooldown_applies_after_recent_trade(patched: list[dict[str, Any]]) -> None:
    now = datetime(2026, 12, 9, 13, 0, tzinfo=UTC)
    last_trade = {"XAUUSDc": now}
    main_mod.run_multi_symbol_scan(
        client=FakeClient([]),  # type: ignore[arg-type]
        api=FakeApi(_runtime()),  # type: ignore[arg-type]
        config=_config(),
        offset_seconds=0,
        symbols=["XAUUSDc"],
        scanned_dedup_keys=set(),
        symbol_last_trade_at=last_trade,
        now_utc=now,
    )
    assert patched[0]["cooldown_until"] is not None
    assert patched[0]["cooldown_until"] > now


def test_paused_runtime_scans_nothing(patched: list[dict[str, Any]]) -> None:
    created = main_mod.run_multi_symbol_scan(
        client=FakeClient([]),  # type: ignore[arg-type]
        api=FakeApi(_runtime(isPaused=True)),  # type: ignore[arg-type]
        config=_config(),
        offset_seconds=0,
        symbols=["XAUUSDc"],
        scanned_dedup_keys=set(),
        symbol_last_trade_at={},
    )
    assert created == 0
    assert patched == []
