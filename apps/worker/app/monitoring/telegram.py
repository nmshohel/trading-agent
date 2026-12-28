"""Telegram alerts for trade events (proposal, fill, close, errors).

Alerts are best-effort: messages go out on a background thread and every
failure is swallowed, so Telegram problems can never block or break trading.
The bot token is part of the request URL, so it is never logged; failures log
only the exception type or HTTP status.
"""

from __future__ import annotations

import html
import logging
import queue
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.mt5.market_data import mt5_epoch_to_utc

logger = logging.getLogger("trading_worker.telegram")

TELEGRAM_API = "https://api.telegram.org"
_MAX_QUEUE = 200
_MAX_TEXT = 4000
# Bangladesh Standard Time (UTC+6, no daylight saving)
_BD_TZ = timezone(timedelta(hours=6))


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _fmt_money(value: float) -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{value:,.2f}"


def _fmt_bd_time(value: datetime) -> str:
    return f"{value.astimezone(_BD_TZ):%Y-%m-%d %H:%M:%S} (BD time)"


class TelegramNotifier:
    """Sends HTML-formatted messages to one Telegram chat."""

    def __init__(
        self,
        *,
        bot_token: str,
        chat_id: str,
        account_label: str = "",
        transport: httpx.BaseTransport | None = None,
        async_send: bool = True,
        timeout_seconds: float = 5.0,
        error_throttle_seconds: float = 600.0,
    ) -> None:
        self.enabled = bool(bot_token.strip() and chat_id.strip())
        self._chat_id = chat_id.strip()
        self._url = f"{TELEGRAM_API}/bot{bot_token.strip()}/sendMessage"
        self._label = account_label
        self._async = async_send
        self._error_throttle = error_throttle_seconds
        self._last_error_at: dict[str, float] = {}
        self._flags: dict[str, bool] = {}
        self._http = (
            httpx.Client(timeout=timeout_seconds, transport=transport)
            if self.enabled
            else None
        )
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=_MAX_QUEUE)
        self._thread: threading.Thread | None = None
        if self.enabled and self._async:
            self._thread = threading.Thread(
                target=self._run, name="telegram-notifier", daemon=True
            )
            self._thread.start()

    # ------------------------------------------------------------------ transport
    def send(self, text: str) -> None:
        if not self.enabled:
            return
        if self._label:
            text = f"<i>{_esc(self._label)}</i>\n{text}"
        text = text[:_MAX_TEXT]
        if not self._async:
            self._deliver(text)
            return
        try:
            self._queue.put_nowait(text)
        except queue.Full:
            logger.warning("Telegram queue full; alert dropped")

    def _run(self) -> None:
        while True:
            text = self._queue.get()
            if text is None:
                return
            self._deliver(text)

    def _deliver(self, text: str) -> None:
        if self._http is None:
            return
        payload = {
            "chat_id": self._chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        for attempt in range(2):
            try:
                res = self._http.post(self._url, json=payload)
                if res.status_code == 429 and attempt == 0:
                    retry_after = 1.0
                    try:
                        retry_after = float(
                            res.json().get("parameters", {}).get("retry_after", 1)
                        )
                    except Exception:
                        pass
                    time.sleep(min(retry_after, 10.0))
                    continue
                if res.status_code >= 400:
                    logger.warning(
                        "Telegram alert rejected",
                        extra={"extra_data": {"status": res.status_code}},
                    )
                return
            except Exception as exc:  # never leak the URL (it holds the token)
                logger.warning(
                    "Telegram alert failed",
                    extra={"extra_data": {"error": type(exc).__name__}},
                )
                return

    def close(self) -> None:
        if self._thread is not None:
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
            self._thread.join(timeout=3.0)
        if self._http is not None:
            self._http.close()

    # ------------------------------------------------------------------ events
    def worker_started(self, *, symbols: list[str], mode: str) -> None:
        self.send(
            "🟢 <b>Trading worker started</b>\n"
            f"Mode: {_esc(mode)}\nSymbols: {_esc(', '.join(symbols))}"
        )

    def worker_stopped(self) -> None:
        self.send("⚪ <b>Trading worker stopped</b>")

    def proposal_created(
        self, *, symbol: str, strategy: str, proposal: dict[str, Any]
    ) -> None:
        direction = str(proposal.get("direction") or "").upper()
        icon = "🟩" if direction == "BUY" else "🟥"
        lines = [
            f"{icon} <b>New signal: {_esc(direction)} {_esc(symbol)}</b>",
            f"Strategy: {_esc(strategy)}",
        ]
        for label, key in (
            ("Entry", "entry"),
            ("SL", "stopLoss"),
            ("TP", "takeProfit"),
            ("Lots", "volume"),
            ("RR", "riskReward"),
            ("Grade", "grade"),
            ("Status", "status"),
        ):
            value = proposal.get(key)
            if value not in (None, ""):
                lines.append(f"{label}: {_esc(value)}")
        self.send("\n".join(lines))

    def execution_result(self, *, symbol: str, outcome: Any) -> None:
        status = str(getattr(outcome, "status", ""))
        if status in ("LOCK_BUSY", "CLAIM_CONFLICT"):
            return  # transient / handled by another attempt
        if getattr(outcome, "ok", False):
            text = f"✅ <b>Order filled: {_esc(symbol)}</b>"
            ticket = getattr(outcome, "broker_position_id", None)
            if ticket:
                text += f"\nTicket: {_esc(ticket)}"
        else:
            text = f"⚠️ <b>Order not filled: {_esc(symbol)}</b>\nStatus: {_esc(status)}"
            retcode = getattr(outcome, "retcode", None)
            if retcode is not None:
                text += f"\nRetcode: {_esc(retcode)}"
            reason = getattr(outcome, "reason", None)
            if reason:
                text += f"\nReason: {_esc(reason)}"
        strategy = getattr(outcome, "strategy_name", None)
        if strategy:
            text += f"\nStrategy: {_esc(strategy)}"
        self.send(text)

    def position_closed(self, closed: ClosedPosition, *, strategy: str | None = None) -> None:
        icon = "💰" if closed.net_profit > 0 else ("🔻" if closed.net_profit < 0 else "➖")
        amount = f"{_fmt_money(closed.net_profit)} {closed.currency}".rstrip()
        lines = [
            f"{icon} <b>Closed {_esc(closed.side)} {_esc(closed.symbol)}</b>",
            f"P/L: <b>{_esc(amount)}</b>",
            f"Open: {_esc(closed.open_price)}",
        ]
        if strategy:
            lines.insert(1, f"Strategy: {_esc(strategy)}")
        if closed.close_price is not None:
            lines.append(f"Close: {_esc(closed.close_price)}")
        if closed.opened_at is not None:
            lines.append(f"Entry time: {_fmt_bd_time(closed.opened_at)}")
        if closed.closed_at is not None:
            lines.append(f"Exit time: {_fmt_bd_time(closed.closed_at)}")
        lines.append(f"Lots: {_esc(closed.volume)} · Ticket: {_esc(closed.ticket)}")
        self.send("\n".join(lines))

    def state_flag(self, key: str, active: bool, *, on_text: str, off_text: str) -> None:
        """Alert only when a boolean state changes (e.g. kill switch, pause)."""
        previous = self._flags.get(key)
        self._flags[key] = active
        if previous is None:
            if active:
                self.send(on_text)
            return
        if previous != active:
            self.send(on_text if active else off_text)

    def error(self, key: str, message: str) -> None:
        """Throttled error alert: the same key is sent at most once per window."""
        now = time.monotonic()
        last = self._last_error_at.get(key)
        if last is not None and now - last < self._error_throttle:
            return
        self._last_error_at[key] = now
        self.send(f"🚨 <b>Worker error</b>\n{_esc(message[:500])}")


# ---------------------------------------------------------------------- closures
@dataclass(frozen=True)
class ClosedPosition:
    ticket: int
    symbol: str
    side: str
    volume: float
    open_price: float
    close_price: float | None
    net_profit: float
    currency: str = ""  # account currency (USD, USC, ...)
    opened_at: datetime | None = None  # UTC
    closed_at: datetime | None = None  # UTC
    comment: str = ""  # MT5 order comment: identifies the proposal


@dataclass(frozen=True)
class _Tracked:
    symbol: str
    side: str
    volume: float
    open_price: float
    open_epoch: int  # MT5 server time
    comment: str


class ClosedPositionWatcher:
    """Detects bot positions that disappeared from MT5 (TP/SL/manual close).

    The first poll only records what is open, so restarts do not re-alert.
    """

    def __init__(self, *, magic: int, symbols: list[str]) -> None:
        self._magic = magic
        self._symbols = set(symbols)
        self._open: dict[int, _Tracked] | None = None

    def poll(
        self, client: Any, *, server_offset_seconds: int
    ) -> list[ClosedPosition]:
        positions = client.positions_get() or []
        current: dict[int, _Tracked] = {}
        for pos in positions:
            if int(getattr(pos, "magic", 0)) != self._magic:
                continue
            symbol = str(getattr(pos, "symbol", ""))
            if self._symbols and symbol not in self._symbols:
                continue
            current[int(pos.ticket)] = _Tracked(
                symbol=symbol,
                side="BUY" if int(getattr(pos, "type", 0)) == 0 else "SELL",
                volume=float(getattr(pos, "volume", 0.0)),
                open_price=float(getattr(pos, "price_open", 0.0)),
                open_epoch=int(getattr(pos, "time", 0)),
                comment=str(getattr(pos, "comment", "") or ""),
            )

        previous = self._open
        self._open = current
        if previous is None:
            return []

        closed: list[ClosedPosition] = []
        gone = [ticket for ticket in previous if ticket not in current]
        currency = (
            str(getattr(client.account_info(), "currency", "") or "") if gone else ""
        )
        for ticket, info in previous.items():
            if ticket in current:
                continue
            deals = client.history_deals_get(position=ticket) or []
            net = 0.0
            close_price: float | None = None
            close_epoch = 0
            for deal in deals:
                net += float(getattr(deal, "profit", 0.0))
                net += float(getattr(deal, "commission", 0.0))
                net += float(getattr(deal, "swap", 0.0))
                net += float(getattr(deal, "fee", 0.0))
                if int(getattr(deal, "entry", 0)) in (1, 2, 3):  # OUT / INOUT / OUT_BY
                    close_price = float(getattr(deal, "price", 0.0))
                    close_epoch = int(getattr(deal, "time", 0))
            closed.append(
                ClosedPosition(
                    ticket=ticket,
                    symbol=info.symbol,
                    side=info.side,
                    volume=info.volume,
                    open_price=info.open_price,
                    close_price=close_price,
                    net_profit=round(net, 2),
                    currency=currency,
                    comment=info.comment,
                    opened_at=(
                        mt5_epoch_to_utc(info.open_epoch, server_offset_seconds)
                        if info.open_epoch > 0
                        else None
                    ),
                    closed_at=(
                        mt5_epoch_to_utc(close_epoch, server_offset_seconds)
                        if close_epoch > 0
                        else None
                    ),
                )
            )
        return closed


def build_notifier(config: Any) -> TelegramNotifier:
    label = f"{config.mt5_account_mode} #{config.mt5_account_login}"
    return TelegramNotifier(
        bot_token=config.telegram_bot_token,
        chat_id=config.telegram_chat_id,
        account_label=label,
    )
