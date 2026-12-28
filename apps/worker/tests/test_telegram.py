from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx

from app.monitoring.telegram import ClosedPositionWatcher, TelegramNotifier

OFFSET = 3 * 3600  # broker server runs at UTC+3


def _server_epoch(*utc: int) -> int:
    return int(datetime(*utc, tzinfo=UTC).timestamp()) + OFFSET


def _notifier(sent: list[dict], status: int = 200, **kwargs) -> TelegramNotifier:
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append({"url": str(request.url), "body": json.loads(request.content)})
        return httpx.Response(status, json={"ok": status < 400})

    return TelegramNotifier(
        bot_token="123:ABC",
        chat_id="42",
        transport=httpx.MockTransport(handler),
        async_send=False,
        **kwargs,
    )


def test_disabled_without_token_sends_nothing() -> None:
    n = TelegramNotifier(bot_token="", chat_id="42", async_send=False)
    assert not n.enabled
    n.send("hello")  # no exception, no transport


def test_proposal_alert_is_html_escaped() -> None:
    sent: list[dict] = []
    n = _notifier(sent)
    n.proposal_created(
        symbol="XAUUSDm",
        strategy="cisd_v1",
        proposal={
            "direction": "BUY",
            "entry": "2650.10",
            "stopLoss": "2645.00",
            "takeProfit": "2660.30",
            "grade": "A<+>",
        },
    )
    assert len(sent) == 1
    body = sent[0]["body"]
    assert sent[0]["url"].endswith("/bot123:ABC/sendMessage")
    assert body["chat_id"] == "42"
    assert body["parse_mode"] == "HTML"
    assert "BUY XAUUSDm" in body["text"]
    assert "SL: 2645.00" in body["text"]
    assert "A&lt;+&gt;" in body["text"]


def test_execution_alert_skips_lock_busy() -> None:
    sent: list[dict] = []
    n = _notifier(sent)
    n.execution_result(
        symbol="XAGUSDm", outcome=SimpleNamespace(ok=False, status="LOCK_BUSY")
    )
    assert sent == []
    n.execution_result(
        symbol="XAGUSDm",
        outcome=SimpleNamespace(ok=True, status="EXECUTED", broker_position_id="99"),
    )
    assert "Order filled: XAGUSDm" in sent[0]["body"]["text"]
    assert "Strategy" not in sent[0]["body"]["text"]
    for ok in (True, False):
        n.execution_result(
            symbol="XAUUSDm",
            outcome=SimpleNamespace(ok=ok, status="X", strategy_name="Ema-Smart-Strategy"),
        )
        assert "Strategy: Ema-Smart-Strategy" in sent[-1]["body"]["text"]


def test_transport_errors_are_swallowed() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    n = TelegramNotifier(
        bot_token="1:x",
        chat_id="1",
        transport=httpx.MockTransport(boom),
        async_send=False,
    )
    n.send("still fine")  # must not raise

    sent: list[dict] = []
    _notifier(sent, status=400).send("bad request")  # must not raise
    assert len(sent) == 1


def test_error_alerts_are_throttled_per_key() -> None:
    sent: list[dict] = []
    n = _notifier(sent, error_throttle_seconds=600)
    n.error("mt5", "down")
    n.error("mt5", "down again")
    n.error("other", "different")
    assert len(sent) == 2


def test_state_flag_alerts_only_on_change() -> None:
    sent: list[dict] = []
    n = _notifier(sent)
    kwargs = {"on_text": "ON", "off_text": "OFF"}
    n.state_flag("kill", False, **kwargs)  # initial inactive: silent
    n.state_flag("kill", False, **kwargs)
    n.state_flag("kill", True, **kwargs)
    n.state_flag("kill", True, **kwargs)
    n.state_flag("kill", False, **kwargs)
    assert [s["body"]["text"] for s in sent] == ["ON", "OFF"]


class _FakeClient:
    def __init__(self) -> None:
        self.positions: list[SimpleNamespace] = []
        self.deals: dict[int, list[SimpleNamespace]] = {}

    def account_info(self):
        return SimpleNamespace(currency="USC")

    def positions_get(self):
        return self.positions

    def history_deals_get(self, *, position: int):
        return self.deals.get(position, [])


def _pos(ticket: int, magic: int = 7, symbol: str = "XAUUSDm") -> SimpleNamespace:
    return SimpleNamespace(
        ticket=ticket,
        magic=magic,
        symbol=symbol,
        type=0,
        volume=0.05,
        price_open=2650.0,
        time=_server_epoch(2026, 12, 25, 13, 5, 0),
        comment=f"AGY:p{ticket}",
    )


def test_watcher_reports_bot_closures_with_net_profit() -> None:
    client = _FakeClient()
    watcher = ClosedPositionWatcher(magic=7, symbols=["XAUUSDm"])

    client.positions = [_pos(1), _pos(2, magic=999)]
    assert watcher.poll(client, server_offset_seconds=OFFSET) == []  # first poll only seeds

    client.positions = [_pos(1), _pos(3)]
    assert watcher.poll(client, server_offset_seconds=OFFSET) == []  # new position, nothing closed

    client.positions = [_pos(3)]
    client.deals[1] = [
        SimpleNamespace(entry=0, price=2650.0, profit=0.0, commission=-0.2, swap=0.0),
        SimpleNamespace(
            entry=1,
            price=2660.0,
            profit=50.0,
            commission=-0.2,
            swap=-0.1,
            time=_server_epoch(2026, 12, 25, 18, 30, 15),
        ),
    ]
    closed = watcher.poll(client, server_offset_seconds=OFFSET)
    assert len(closed) == 1
    c = closed[0]
    assert (c.ticket, c.symbol, c.side) == (1, "XAUUSDm", "BUY")
    assert c.close_price == 2660.0
    assert c.net_profit == 49.5

    sent: list[dict] = []
    assert c.comment == "AGY:p1"
    _notifier(sent).position_closed(c, strategy="Ema-20-Low-High")
    assert "Strategy: Ema-20-Low-High" in sent[0]["body"]["text"]
    assert "P/L: <b>+49.50 USC</b>" in sent[0]["body"]["text"]
    text = sent[0]["body"]["text"]
    assert "Entry time: 2026-12-25 19:05:00 (BD time)" in text
    assert "Exit time: 2026-12-26 00:30:15 (BD time)" in text
