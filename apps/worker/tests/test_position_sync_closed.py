from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from app.jobs.position_sync import run_position_sync

T_OPEN = int(datetime(2026, 12, 11, 12, 15, tzinfo=UTC).timestamp())  # server time
T_CLOSE = int(datetime(2026, 12, 11, 13, 37, tzinfo=UTC).timestamp())


def _deal(**kw: Any) -> SimpleNamespace:
    base = {"commission": 0.0, "swap": 0.0, "fee": 0.0, "profit": 0.0, "magic": 260101}
    base.update(kw)
    return SimpleNamespace(**base)


class _Client:
    def __init__(self) -> None:
        self.positions: list[Any] = []
        self.deals = [
            # SELL position 77 opened by the bot, closed by SL
            _deal(position_id=77, symbol="XAUUSDm", type=1, entry=0, time=T_OPEN,
                  price=3725.535, volume=0.02),
            _deal(position_id=77, symbol="XAUUSDm", type=0, entry=1, time=T_CLOSE,
                  price=3735.491, volume=0.02, profit=-19.91, commission=-0.1),
            # balance deposit: ignored
            _deal(position_id=0, symbol="", type=2, entry=0, time=T_OPEN, price=0.0,
                  volume=0.0, profit=5000.0),
            # other symbol: ignored
            _deal(position_id=88, symbol="EURUSDm", type=0, entry=0, time=T_OPEN,
                  price=1.1, volume=0.1),
            _deal(position_id=88, symbol="EURUSDm", type=1, entry=1, time=T_CLOSE,
                  price=1.2, volume=0.1),
        ]

    def positions_get(self) -> list[Any]:
        return self.positions

    def history_deals_get(self, *_args: Any, **_kw: Any) -> list[Any]:
        return self.deals


class _Api:
    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []

    def sync_positions(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.payloads.append(payload)
        return {"syncedCount": len(payload["positions"])}


def _config() -> SimpleNamespace:
    return SimpleNamespace(
        symbol_list=["XAUUSDm", "XAGUSDm"], mt5_symbol="XAUUSDm", mt5_magic_number=260101
    )


def test_closed_position_is_sent_once_with_pnl() -> None:
    client, api, reported = _Client(), _Api(), set()
    kwargs = dict(
        client=client,
        api=api,
        config=_config(),
        broker_account_id="acct",
        server_offset_seconds=7200,
        reported_closed=reported,
    )
    run_position_sync(**kwargs)
    items = api.payloads[0]["positions"]
    assert len(items) == 1
    item = items[0]
    assert item["brokerPositionId"] == "77"
    assert item["status"] == "CLOSED"
    assert item["side"] == "SELL"
    assert item["openPrice"] == "3725.535"
    assert item["closePrice"] == "3735.491"
    assert item["profit"] == "-19.91"
    assert item["commission"] == "-0.10"
    assert item["isBotManaged"] is True
    assert item["openedAt"] == "2026-12-11T10:15:00Z"  # server offset removed
    assert item["closedAt"] == "2026-12-11T11:37:00Z"

    run_position_sync(**kwargs)
    assert api.payloads[1]["positions"] == []  # not re-sent


def test_still_open_position_is_not_marked_closed() -> None:
    client, api = _Client(), _Api()
    client.deals = client.deals[:1]  # only the IN deal exists
    client.positions = [
        SimpleNamespace(ticket=77, symbol="XAUUSDm", magic=260101, time=T_OPEN, type=1,
                        sl=3735.491, tp=3705.623, volume=0.02, price_open=3725.535,
                        price_current=3720.0, profit=11.0, swap=0.0)
    ]
    run_position_sync(
        client=client,
        api=api,
        config=_config(),
        broker_account_id="acct",
        server_offset_seconds=0,
        reported_closed=set(),
    )
    items = api.payloads[0]["positions"]
    assert [i["status"] for i in items] == ["OPEN"]
