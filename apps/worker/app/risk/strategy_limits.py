"""Risk limits that belong to one strategy instead of the whole account."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

EMA_SMART = "Ema-Smart-Strategy"


@dataclass(frozen=True)
class StrategyLimits:
    risk_percent: Decimal
    min_reward_risk: Decimal  # at the live price, when the order is sent
    max_trades_per_symbol: int
    daily_loss_percent: Decimal
    weekly_loss_percent: Decimal
    max_consecutive_losses: int
    max_actual_risk_percent: Decimal  # after the fill; beyond it the trade is closed


STRATEGY_LIMITS: dict[str, StrategyLimits] = {
    EMA_SMART: StrategyLimits(
        risk_percent=Decimal("0.25"),
        min_reward_risk=Decimal("1.8"),
        max_trades_per_symbol=3,
        daily_loss_percent=Decimal("1"),
        weekly_loss_percent=Decimal("4"),
        max_consecutive_losses=3,
        max_actual_risk_percent=Decimal("0.375"),
    )
}


def limits_for(strategy_name: str) -> StrategyLimits | None:
    """None = the strategy follows the account's Trading Settings."""
    return STRATEGY_LIMITS.get(strategy_name)


def _loss_percent(pnl: Any, starting_equity: Any) -> Decimal:
    start = Decimal(str(starting_equity or 0))
    return -Decimal(str(pnl or 0)) / start * 100 if start > 0 else Decimal("100")


def limit_reached(
    limits: StrategyLimits, runtime: dict[str, Any], strategy_id: str, symbol: str
) -> str | None:
    """Reason code when this strategy may not open a trade on `symbol` now.

    The numbers come from the API (`strategyStats`); without them the strategy does not
    trade, because its limits cannot be checked.
    """
    stats = (runtime.get("strategyStats") or {}).get(strategy_id)
    if not isinstance(stats, dict):
        return "STRATEGY_STATS_MISSING"
    if int((stats.get("tradesToday") or {}).get(symbol, 0)) >= limits.max_trades_per_symbol:
        return "STRATEGY_DAILY_TRADES"
    if int((stats.get("lossStreakToday") or {}).get(symbol, 0)) >= limits.max_consecutive_losses:
        return "STRATEGY_LOSS_STREAK"
    # Without a recorded start of the day or week, measure against the account balance
    balance = (runtime.get("account") or {}).get("balance")
    day = (runtime.get("dailySnapshot") or {}).get("startingEquity") or balance
    week = (runtime.get("weeklySnapshot") or {}).get("startingEquity") or balance
    if _loss_percent(stats.get("dayPnl"), day) >= limits.daily_loss_percent:
        return "STRATEGY_DAILY_LOSS"
    if _loss_percent(stats.get("weekPnl"), week) >= limits.weekly_loss_percent:
        return "STRATEGY_WEEKLY_LOSS"
    return None
