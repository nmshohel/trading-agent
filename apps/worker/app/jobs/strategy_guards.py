"""Jobs around Ema-Smart-Strategy trades: safety closes and blocked-signal results.

- Gold is closed on Friday from 20:30 UTC, so no trade meets the Monday gap.
- A fill whose real risk exceeds the strategy's cap is closed at once.
- A signal that could not be traded gets a hypothetical result in R, so the comparison
  with the other strategy stays fair.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.api_client import WorkerApiClient
from app.config import WorkerConfig
from app.jobs.indicator_exit import IndicatorExitTracker, close_at_market
from app.market.instruments import resolve_instrument_profile
from app.monitoring.logging import get_logger
from app.monitoring.telegram import TelegramNotifier
from app.mt5.client import MT5Client
from app.mt5.execution import ORDER_TYPE_BUY
from app.mt5.market_data import CandleBar, fetch_closed_candles
from app.queue.locks import ExecutionLockManager
from app.risk.strategy_limits import EMA_SMART, limits_for
from app.strategy.ema_smart import friday_flat_time

logger = get_logger("trading_worker.strategy_guards")
RETRY_SECONDS = 30.0
MAX_RESULT_BARS = 3000


class StrategyGuards:
    """Keeps per-ticket state between loops (checked risk, last close attempt)."""

    def __init__(self) -> None:
        self._risk_checked: set[int] = set()
        self._last_attempt: dict[int, float] = {}

    def _due_reason(self, client: MT5Client, pos: Any, now: datetime) -> str | None:
        symbol = str(pos.symbol)
        if resolve_instrument_profile(symbol).weekend_closed and friday_flat_time(now):
            return "WEEKEND_CLOSE"
        ticket = int(pos.ticket)
        if ticket in self._risk_checked:
            return None
        limits = limits_for(EMA_SMART)
        stop = float(getattr(pos, "sl", 0) or 0)
        equity = float(getattr(client.account_info(), "equity", 0) or 0)
        if limits is None or stop <= 0 or equity <= 0:
            return None
        loss = client.order_calc_profit(
            int(pos.type), symbol, float(pos.volume), float(pos.price_open), stop
        )
        if loss is None:
            return None
        if Decimal(str(-loss / equity * 100)) > limits.max_actual_risk_percent:
            return "RISK_AFTER_FILL"
        self._risk_checked.add(ticket)
        return None

    def run(
        self,
        *,
        client: MT5Client,
        api: WorkerApiClient,
        config: WorkerConfig,
        locks: ExecutionLockManager,
        tracker: IndicatorExitTracker,
        offset_seconds: int,
        settings: dict[str, Any] | None = None,
        notifier: TelegramNotifier | None = None,
        now_utc: datetime | None = None,
    ) -> int:
        """Close positions of the strategy that may not stay open. Returns how many."""
        now = now_utc or datetime.now(UTC)
        closed = 0
        for pos in client.positions_get() or []:
            if int(getattr(pos, "magic", 0)) != config.mt5_magic_number:
                continue
            info = tracker.lookup(str(getattr(pos, "comment", "")))
            if info is None or info.get("strategy") != EMA_SMART:
                continue
            reason = self._due_reason(client, pos, now)
            ticket = int(pos.ticket)
            if reason is None or (
                time.monotonic() - self._last_attempt.get(ticket, -RETRY_SECONDS) < RETRY_SECONDS
            ):
                continue
            login = str(config.mt5_account_login)
            token = locks.acquire(login, ttl_seconds=30)
            if token is None:
                continue
            self._last_attempt[ticket] = time.monotonic()
            try:
                ok, retcode, fill = close_at_market(
                    client=client, config=config, settings=settings or {}, pos=pos,
                    offset_seconds=offset_seconds, reason=str(ticket),
                )
            finally:
                locks.release(login, token)
            side = "BUY" if int(pos.type) == ORDER_TYPE_BUY else "SELL"
            text = f"{EMA_SMART}: {pos.symbol} {side} #{ticket} {reason}"
            text += f" closed at {fill}" if ok else f" close FAILED (retcode={retcode})"
            closed += int(ok)
            (logger.info if ok else logger.warning)(text)
            if notifier is not None:
                if ok:
                    notifier.send(f"⏹️ {text}")
                else:
                    notifier.error(f"guard:{ticket}", text)
            api.send_event(
                severity="INFO" if ok else "WARN",
                message=text,
                metadata={
                    "exitReason": reason, "brokerPositionId": str(ticket),
                    "symbol": str(pos.symbol), "retcode": retcode, "fillPrice": fill,
                },
            )
        return closed


def hypothetical_r(
    *,
    direction: str,
    entry: Decimal,
    stop: Decimal,
    target: Decimal,
    spread: Decimal,
    signal_close: datetime,
    bars: list[CandleBar],
    flat_on_friday: bool,
) -> Decimal | None:
    """Result a signal would have had on later M5 candles (bid prices); None = still open.

    The stop counts first when one candle reaches both prices.
    """
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    buy = direction == "BUY"
    for b in sorted(bars, key=lambda x: x.candle_time):
        if b.candle_time < signal_close:
            continue
        ask = Decimal("0") if buy else spread
        exit_price: Decimal | None = None
        if flat_on_friday and friday_flat_time(b.candle_time):
            exit_price = b.open + ask
        elif (b.low <= stop) if buy else (b.high + ask >= stop):
            exit_price = min(stop, b.open) if buy else max(stop, b.open + ask)
        elif (b.high >= target) if buy else (b.low + ask <= target):
            exit_price = target
        if exit_price is not None:
            move = exit_price - entry if buy else entry - exit_price
            return (move / risk).quantize(Decimal("0.001"))
    return None


def resolve_blocked_signals(
    *,
    client: MT5Client,
    api: WorkerApiClient,
    offset_seconds: int,
    now_utc: datetime | None = None,
) -> int:
    """Give finished BLOCKED signals of Ema-Smart-Strategy their hypothetical R."""
    now = now_utc or datetime.now(UTC)
    done = 0
    for s in api.get_unresolved_setups(EMA_SMART):
        signal_close = datetime.fromisoformat(
            str(s["signalCandleTime"]).replace("Z", "+00:00")
        ) + timedelta(minutes=5)
        count = min(MAX_RESULT_BARS, int((now - signal_close).total_seconds() // 300) + 2)
        if count < 2:
            continue
        bars = fetch_closed_candles(client, s["symbol"], "M5", count, offset_seconds)
        result = hypothetical_r(
            direction=str(s["direction"]),
            entry=Decimal(str(s["entry"])),
            stop=Decimal(str(s["stopLoss"])),
            target=Decimal(str(s["takeProfit"])),
            spread=Decimal(str(s["spread"])),
            signal_close=signal_close,
            bars=bars,
            flat_on_friday=resolve_instrument_profile(str(s["symbol"])).weekend_closed,
        )
        if result is not None:
            api.set_setup_result(str(s["id"]), str(result))
            done += 1
    return done
