"""Open position synchronization job (MT5 -> internal API)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.api_client import WorkerApiClient
from app.config import WorkerConfig
from app.mt5.client import MT5Client
from app.mt5.execution import ORDER_TYPE_BUY
from app.mt5.market_data import mt5_epoch_to_utc

# Closed-position history window scanned on each sync, and tickets already
# reported as CLOSED during this worker run (so each closure is sent once).
CLOSED_LOOKBACK = timedelta(days=3)
DEAL_ENTRY_IN = 0
_REPORTED_CLOSED: set[int] = set()


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def closed_position_items(
    *,
    client: MT5Client,
    config: WorkerConfig,
    open_tickets: set[int],
    server_offset_seconds: int,
    reported: set[int],
    now_utc: datetime | None = None,
) -> tuple[list[dict[str, Any]], list[int]]:
    """Build CLOSED sync items for positions that left MT5 (TP / SL / manual).

    MT5 drops a position from positions_get() once it closes, so the sync payload
    alone never tells the API about it. We rebuild each closed position from its
    deal history and send it with status CLOSED.
    """
    now = now_utc or datetime.now(UTC)
    deals = client.history_deals_get(now - CLOSED_LOOKBACK, now + timedelta(days=1)) or []
    traded = set(config.symbol_list)

    by_position: dict[int, list[Any]] = {}
    for deal in deals:
        pid = int(getattr(deal, "position_id", 0) or 0)
        if pid <= 0 or str(getattr(deal, "symbol", "")) not in traded:
            continue
        if int(getattr(deal, "type", -1)) not in (0, 1):  # BUY / SELL deals only
            continue
        by_position.setdefault(pid, []).append(deal)

    items: list[dict[str, Any]] = []
    tickets: list[int] = []
    for pid, pos_deals in by_position.items():
        if pid in open_tickets or pid in reported:
            continue
        pos_deals.sort(key=lambda d: int(getattr(d, "time", 0)))
        entry = next(
            (d for d in pos_deals if int(getattr(d, "entry", -1)) == DEAL_ENTRY_IN), None
        )
        exits = [d for d in pos_deals if int(getattr(d, "entry", -1)) != DEAL_ENTRY_IN]
        if entry is None or not exits:
            continue  # opened before the window, or not closed yet
        last = exits[-1]
        profit = sum(float(getattr(d, "profit", 0.0)) for d in pos_deals)
        commission = sum(
            float(getattr(d, "commission", 0.0)) + float(getattr(d, "fee", 0.0))
            for d in pos_deals
        )
        swap = sum(float(getattr(d, "swap", 0.0)) for d in pos_deals)
        magic = int(getattr(entry, "magic", 0))
        close_price = str(getattr(last, "price", 0))
        items.append(
            {
                "brokerPositionId": str(pid),
                "symbol": str(entry.symbol),
                "side": "BUY" if int(entry.type) == ORDER_TYPE_BUY else "SELL",
                "volume": str(getattr(entry, "volume", 0)),
                "openPrice": str(getattr(entry, "price", 0)),
                "currentPrice": close_price,
                "closePrice": close_price,
                "profit": f"{profit:.2f}",
                "commission": f"{commission:.2f}",
                "swap": f"{swap:.2f}",
                "magicNumber": magic,
                "isBotManaged": magic == config.mt5_magic_number,
                "status": "CLOSED",
                "openedAt": _iso(
                    mt5_epoch_to_utc(int(entry.time), server_offset_seconds)
                ),
                "closedAt": _iso(mt5_epoch_to_utc(int(last.time), server_offset_seconds)),
            }
        )
        tickets.append(pid)
    return items, tickets


def run_position_sync(
    *,
    client: MT5Client,
    api: WorkerApiClient,
    config: WorkerConfig,
    broker_account_id: str,
    server_offset_seconds: int,
    reported_closed: set[int] | None = None,
) -> int:
    """Read live MT5 positions for all traded symbols and sync to API."""
    traded = set(config.symbol_list)
    mt5_positions = [
        p
        for p in (client.positions_get() or [])
        if str(getattr(p, "symbol", config.mt5_symbol)) in traded
    ]
    payload_items: list[dict[str, Any]] = []

    for pos in mt5_positions:
        magic = int(getattr(pos, "magic", 0))
        opened_epoch = int(getattr(pos, "time", 0))
        opened_utc = mt5_epoch_to_utc(opened_epoch, server_offset_seconds)
        pos_type = int(getattr(pos, "type", ORDER_TYPE_BUY))
        sl = getattr(pos, "sl", 0.0)
        tp = getattr(pos, "tp", 0.0)

        payload_items.append(
            {
                "brokerPositionId": str(pos.ticket),
                "symbol": str(getattr(pos, "symbol", config.mt5_symbol)),
                "side": "BUY" if pos_type == ORDER_TYPE_BUY else "SELL",
                "volume": str(getattr(pos, "volume", 0)),
                "openPrice": str(getattr(pos, "price_open", 0)),
                "currentPrice": str(getattr(pos, "price_current", 0)),
                "stopLoss": str(sl) if sl and float(sl) > 0 else None,
                "takeProfit": str(tp) if tp and float(tp) > 0 else None,
                "profit": str(getattr(pos, "profit", 0)),
                "commission": "0",
                "swap": str(getattr(pos, "swap", 0)),
                "magicNumber": magic,
                "isBotManaged": magic == config.mt5_magic_number,
                "status": "OPEN",
                "openedAt": opened_utc.isoformat().replace("+00:00", "Z"),
            }
        )

    reported = _REPORTED_CLOSED if reported_closed is None else reported_closed
    closed_items, closed_tickets = closed_position_items(
        client=client,
        config=config,
        open_tickets={int(p.ticket) for p in mt5_positions},
        server_offset_seconds=server_offset_seconds,
        reported=reported,
    )
    payload_items.extend(closed_items)

    res = api.sync_positions(
        {"brokerAccountId": broker_account_id, "positions": payload_items}
    )
    reported.update(closed_tickets)  # only after the API accepted them
    return int(res.get("syncedCount", len(payload_items)))
