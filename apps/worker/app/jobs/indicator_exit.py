"""Indicator-based exits for strategies whose exit is a rule, not a TP.

When the worker creates a proposal for such a strategy it records the proposal id
here (persisted to disk, so a restart keeps managing open trades). Every loop the
job looks at the bot's open MT5 positions; for a tracked one it waits for the next
closed candle after the fill, on the timeframe the trade was entered on (M5 or M15),
and closes the position at market when the exit rule fires:
  Ema-20-Low-High  BUY: close below EMA20(low), SELL: close above EMA20(high)

The close goes straight to MT5 under the account execution lock. Position sync then
reports the position as CLOSED to the API from the deal history, exactly like a TP
or SL closure, so no API change is needed.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from app.api_client import WorkerApiClient
from app.config import WorkerConfig
from app.market.instruments import effective_deviation_points, resolve_instrument_profile
from app.monitoring.logging import get_logger
from app.mt5.client import MT5Client
from app.mt5.execution import (
    FILLING_MODE_TO_MT5,
    ORDER_TIME_GTC,
    ORDER_TYPE_BUY,
    ORDER_TYPE_SELL,
    TRADE_ACTION_DEAL,
    TRADE_RETCODE_DONE,
    TRADE_RETCODE_DONE_PARTIAL,
    proposal_comment,
)
from app.mt5.market_data import (
    CandleBar,
    SupportedTimeframe,
    fetch_closed_candles,
    fetch_live_tick,
    mt5_epoch_to_utc,
)
from app.mt5.symbols import verify_symbol
from app.queue.locks import ExecutionLockManager
from app.strategy import ema_20_low_high
from app.strategy.ema_20_low_high import EMA_HISTORY_BARS

logger = get_logger("trading_worker.indicator_exit")

DEFAULT_STATE_PATH = Path(__file__).resolve().parents[2] / "state" / "indicator_exit.json"
Direction = Literal["BUY", "SELL"]
# Strategies whose positions this job manages: (exit rule, exit level label by direction)
EXIT_RULES: dict[str, tuple[Callable[[list[CandleBar], Direction], bool], dict[str, str]]] = {
    ema_20_low_high.STRATEGY_NAME: (
        ema_20_low_high.ema_band_exit_due,
        {"BUY": "below EMA20(low)", "SELL": "above EMA20(high)"},
    ),
}
EXIT_RULE_STRATEGIES = frozenset(EXIT_RULES)
# Candle length per entry timeframe; trades tracked before it was recorded are M5
EXIT_TIMEFRAMES: dict[SupportedTimeframe, timedelta] = {
    "M5": timedelta(minutes=5),
    "M15": timedelta(minutes=15),
}
KEEP_DAYS = 14
MAX_ATTEMPTS_PER_CANDLE = 3


class IndicatorExitTracker:
    """Proposal ids (as written into the MT5 order comment) of exit-managed trades."""

    def __init__(self, path: Path = DEFAULT_STATE_PATH) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            self._items = dict(raw.get("proposals", {}))
        except (OSError, ValueError):
            self._items = {}

    def track(
        self,
        *,
        proposal_id: str,
        strategy: str,
        symbol: str,
        direction: str,
        timeframe: str = "M5",
    ) -> None:
        with self._lock:
            self._items[proposal_comment(proposal_id)] = {
                "proposalId": proposal_id,
                "strategy": strategy,
                "symbol": symbol,
                "direction": direction,
                "timeframe": timeframe,
                "trackedAt": datetime.now(UTC).isoformat(),
            }
            self._prune()
            self._save()

    def lookup(self, comment: str) -> dict[str, Any] | None:
        return self._items.get(comment)

    def __len__(self) -> int:
        return len(self._items)

    def _prune(self) -> None:
        cutoff = datetime.now(UTC) - timedelta(days=KEEP_DAYS)
        self._items = {
            k: v
            for k, v in self._items.items()
            if datetime.fromisoformat(str(v.get("trackedAt"))) >= cutoff
        }

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"proposals": self._items}, indent=2), encoding="utf-8")
        tmp.replace(self.path)


def _close_at_market(
    *,
    client: MT5Client,
    config: WorkerConfig,
    settings: dict[str, Any],
    pos: Any,
    offset_seconds: int,
    reason: str,
) -> tuple[bool, int | None, str | None]:
    """Send a market close for one MT5 position. Returns (ok, retcode, fill_price)."""
    symbol_specs = verify_symbol(client, str(pos.symbol))
    deviation = effective_deviation_points(
        resolve_instrument_profile(symbol_specs.symbol),
        int(settings.get("maxDeviationPoints", 30)),
        symbol_specs.point,
    )
    quote = fetch_live_tick(client, symbol_specs.symbol, offset_seconds)
    if quote is None:
        return False, None, None
    is_buy = int(getattr(pos, "type", ORDER_TYPE_BUY)) == ORDER_TYPE_BUY
    order_type = ORDER_TYPE_SELL if is_buy else ORDER_TYPE_BUY
    price = quote.bid if is_buy else quote.ask
    req = {
        "action": TRADE_ACTION_DEAL,
        "symbol": symbol_specs.symbol,
        "position": int(pos.ticket),
        "volume": float(getattr(pos, "volume", 0)),
        "type": order_type,
        "price": float(price),
        "deviation": deviation,
        "magic": config.mt5_magic_number,
        "comment": f"AGY:EX:{reason}"[:31],
        "type_time": ORDER_TIME_GTC,
        "type_filling": FILLING_MODE_TO_MT5[symbol_specs.filling_mode],
    }
    check = client.order_check(req)
    if check is None or int(getattr(check, "retcode", -1)) != 0:
        return False, None if check is None else int(getattr(check, "retcode", -1)), None
    res = client.order_send(req)
    retcode = -1 if res is None else int(getattr(res, "retcode", -1))
    if retcode not in (TRADE_RETCODE_DONE, TRADE_RETCODE_DONE_PARTIAL):
        return False, retcode, None
    return True, retcode, str(getattr(res, "price", price))


def run_indicator_exits(
    *,
    client: MT5Client,
    api: WorkerApiClient,
    config: WorkerConfig,
    locks: ExecutionLockManager,
    tracker: IndicatorExitTracker,
    offset_seconds: int,
    checked: dict[int, datetime],
    settings: dict[str, Any] | None = None,
    attempts: dict[tuple[int, datetime], int] | None = None,
    now_utc: datetime | None = None,
) -> int:
    """Close tracked positions whose exit rule fired on the latest closed candle.

    `checked` remembers the last candle evaluated per ticket, so each candle is
    acted on once. Returns the number of positions closed.
    """
    if len(tracker) == 0:
        return 0
    positions = [
        p
        for p in (client.positions_get() or [])
        if int(getattr(p, "magic", 0)) == config.mt5_magic_number
    ]
    attempts = attempts if attempts is not None else {}
    now = now_utc or datetime.now(UTC)
    closed = 0
    bars_cache: dict[tuple[str, SupportedTimeframe], list[CandleBar]] = {}
    for pos in positions:
        info = tracker.lookup(str(getattr(pos, "comment", "")))
        if info is None or info.get("strategy") not in EXIT_RULE_STRATEGIES:
            continue
        symbol = str(pos.symbol)
        ticket = int(pos.ticket)
        tf: SupportedTimeframe = "M15" if info.get("timeframe") == "M15" else "M5"
        length = EXIT_TIMEFRAMES[tf]
        seen = checked.get(ticket)
        # The candle after `seen` closes at seen + 2 candles: nothing new to read before then
        if seen is not None and now < seen + 2 * length:
            continue
        if (symbol, tf) not in bars_cache:
            bars_cache[(symbol, tf)] = fetch_closed_candles(
                client, symbol, tf, EMA_HISTORY_BARS, offset_seconds
            )
        bars = bars_cache[(symbol, tf)]
        if not bars:
            continue
        last = bars[-1]
        opened = mt5_epoch_to_utc(int(getattr(pos, "time", 0)), offset_seconds)
        # Only candles that closed after the fill count, each one once
        if last.candle_time + length <= opened or checked.get(ticket) == last.candle_time:
            continue
        checked[ticket] = last.candle_time
        direction: Direction = (
            "BUY" if int(getattr(pos, "type", ORDER_TYPE_BUY)) == ORDER_TYPE_BUY else "SELL"
        )
        exit_due, exit_labels = EXIT_RULES[str(info.get("strategy"))]
        if not exit_due(bars, direction):
            continue

        login = str(config.mt5_account_login)
        token = locks.acquire(login, ttl_seconds=30)
        if token is None:
            checked.pop(ticket, None)  # lock busy: retry this candle next loop
            continue
        try:
            ok, retcode, fill = _close_at_market(
                client=client,
                config=config,
                settings=settings or {},
                pos=pos,
                offset_seconds=offset_seconds,
                reason=str(ticket),
            )
        finally:
            locks.release(login, token)

        meta = {
            "symbol": symbol,
            "brokerPositionId": str(ticket),
            "strategy": info.get("strategy"),
            "direction": direction,
            "timeframe": tf,
            "candleClose": str(last.close),
            "candleTime": last.candle_time.isoformat(),
            "retcode": retcode,
            "fillPrice": fill,
        }
        if ok:
            closed += 1
            message = (
                f"{symbol} {direction} #{ticket} closed by {info.get('strategy')} exit: "
                f"{tf} close {last.close} {exit_labels[direction]}"
            )
            logger.info(message, extra={"extra_data": meta})
            api.send_event(severity="INFO", message=message, metadata=meta)
        else:
            key = (ticket, last.candle_time)
            attempts[key] = attempts.get(key, 0) + 1
            if attempts[key] < MAX_ATTEMPTS_PER_CANDLE:
                checked.pop(ticket, None)  # retry on the next loop
            message = f"{symbol} #{ticket} indicator exit failed (retcode={retcode})"
            logger.warning(message, extra={"extra_data": meta})
            api.send_event(severity="WARN", message=message, metadata=meta)
    return closed
