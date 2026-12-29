"""Account loss limits: records the start of the day and week, and what was lost since.

The pre-trade checks compare live equity with these records, so without this job the
daily and weekly loss limits in Trading Settings do nothing.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from app.api_client import WorkerApiClient
from app.config import WorkerConfig
from app.monitoring.logging import get_logger
from app.monitoring.telegram import TelegramNotifier
from app.mt5.account import verify_account
from app.mt5.client import MT5Client
from app.risk.limits import compute_drawdown_percent

logger = get_logger("trading_worker.risk_limits")

RESEND_SECONDS = 60.0
# MT5 deal types that move money without trading: balance, credit, bonus
TRANSFER_DEAL_TYPES = (2, 3, 6)


def trading_pnl_since(deals: list[Any], since: datetime, offset_seconds: int) -> Decimal:
    """Net result of the deals since `since` (UTC); deposits and withdrawals excluded."""
    start = since.timestamp() + offset_seconds  # deal times are in server time
    total = Decimal("0")
    for deal in deals:
        if int(getattr(deal, "type", -1)) in TRANSFER_DEAL_TYPES:
            continue
        if int(getattr(deal, "time", 0)) < start:
            continue
        for field in ("profit", "commission", "swap", "fee"):
            total += Decimal(str(getattr(deal, field, 0) or 0))
    return total


def _stored_trip(snapshot: dict[str, Any] | None, date_key: str, date: str) -> bool:
    """True when the API already holds an uncleared trip for this same day or week."""
    return (
        bool(snapshot)
        and str(snapshot.get(date_key, ""))[:10] == date
        and bool(snapshot.get("isTripped"))
        and not snapshot.get("resetAt")
    )


class RiskLimitSync:
    """Sends the day/week records every minute, and at once when a day or a limit turns."""

    def __init__(self) -> None:
        self._last_state: tuple[str, bool, bool] | None = None
        self._last_sent = 0.0

    def run(
        self,
        *,
        client: MT5Client,
        api: WorkerApiClient,
        config: WorkerConfig,
        runtime: dict[str, Any],
        offset_seconds: int,
        notifier: TelegramNotifier | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        account_id = (runtime.get("account") or {}).get("id")
        settings = runtime.get("settings") or {}
        if not account_id or not settings.get("dailyLossLimit"):
            return
        if not settings.get("weeklyLossLimit"):
            return
        now = now_utc or datetime.now(UTC)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week = day - timedelta(days=day.weekday())

        deals = client.history_deals_get(week - timedelta(days=1), now + timedelta(days=1))
        if deals is None:
            logger.warning("Deal history unavailable; loss limits keep the last record")
            return
        # Read after the deals: a trade closing in between then shows too little loss for
        # one cycle, never a loss counted twice
        account = verify_account(client, config)
        day_pnl = trading_pnl_since(list(deals), day, offset_seconds)
        week_pnl = trading_pnl_since(list(deals), week, offset_seconds)
        day_start = account.balance - day_pnl
        week_start = account.balance - week_pnl
        day_limit = Decimal(str(settings["dailyLossLimit"]))
        week_limit = Decimal(str(settings["weeklyLossLimit"]))
        day_tripped = compute_drawdown_percent(day_start, account.equity) >= day_limit
        week_tripped = compute_drawdown_percent(week_start, account.equity) >= week_limit

        date, week_date = day.date().isoformat(), week.date().isoformat()
        state = (date, day_tripped, week_tripped)
        if state != self._last_state or time.monotonic() - self._last_sent >= RESEND_SECONDS:
            try:
                api.sync_risk_snapshots(
                    {
                        "brokerAccountId": str(account_id),
                        "date": date,
                        "weekStart": week_date,
                        "startingDailyEquity": str(day_start),
                        "startingWeeklyEquity": str(week_start),
                        "currentEquity": str(account.equity),
                        "realizedDailyPnl": str(day_pnl),
                        "realizedWeeklyPnl": str(week_pnl),
                        "unrealizedPnl": str(account.equity - account.balance),
                        "dailyLossLimit": str(day_limit),
                        "weeklyLossLimit": str(week_limit),
                        "dailyTripped": day_tripped,
                        "weeklyTripped": week_tripped,
                    }
                )
                self._last_state = state
                self._last_sent = time.monotonic()
            except httpx.HTTPError as exc:
                logger.warning(
                    "Loss limit sync failed", extra={"extra_data": {"error": str(exc)}}
                )

        if notifier is None:
            return
        notifier.state_flag(
            "dailyLossLimit",
            day_tripped or _stored_trip(runtime.get("dailySnapshot"), "date", date),
            on_text=(
                f"🛑 <b>Daily loss limit reached</b> ({day_limit:.2f}%)\n"
                "New trades are blocked until 06:00 AM BD time. Open trades keep running."
            ),
            off_text="✅ New day — daily loss limit cleared",
        )
        notifier.state_flag(
            "weeklyLossLimit",
            week_tripped or _stored_trip(runtime.get("weeklySnapshot"), "weekStart", week_date),
            on_text=(
                f"🛑 <b>Weekly loss limit reached</b> ({week_limit:.2f}%)\n"
                "New trades are blocked until Monday 06:00 AM BD time, or until you reset it "
                "in Settings after the loss is back under the limit. Open trades keep running."
            ),
            off_text="✅ Weekly loss limit cleared",
        )
