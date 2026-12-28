"""Registry of the strategies the worker can build from the API's strategy rows.

Order = priority when several strategies trigger on the same symbol & candle:
only the first proposal per symbol per scan cycle is created.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.strategy.base import BaseStrategy
from app.strategy.ema_20_low_high import Ema20LowHighStrategy
from app.strategy.ema_smart import EmaSmartStrategy

# DB parameter (camelCase) -> constructor kwarg (snake_case) for shared knobs
_COMMON_PARAMS: dict[str, str] = {
    "slBufferAtr": "sl_buffer_atr",
    "minSlAtrM3": "min_sl_atr_m3",
    "maxSlAtrM5": "max_sl_atr_m5",
    "maxSpreadToRisk": "max_spread_to_risk",
    "targetRewardRisk": "target_reward_risk",
    "minScore": "min_score",
}

_SPECIFIC_PARAMS: dict[str, dict[str, str]] = {
    "Ema-20-Low-High": {
        "emaPeriod": "ema_period",
        "stopBufferAtr": "stop_buffer_atr",
        "minStopAtr": "min_stop_atr",
        "freshBreak": "fresh_break",
        "m15Trend": "m15_trend",
        "m15AdxMin": "m15_adx_min",
    },
}

STRATEGY_CLASSES: dict[str, Callable[..., BaseStrategy]] = {
    "Ema-Smart-Strategy": EmaSmartStrategy,  # has priority over the other (owner)
    "Ema-20-Low-High": Ema20LowHighStrategy,
}

MULTI_SYMBOL_STRATEGIES: tuple[str, ...] = tuple(STRATEGY_CLASSES)


def build_multi_symbol_strategy(
    name: str,
    *,
    strategy_id: str | None = None,
    version: str = "1.0.0",
    parameters: dict[str, Any] | None = None,
    price_digits: int = 2,
) -> BaseStrategy | None:
    """Build a registered strategy from DB-style camelCase parameters."""
    cls = STRATEGY_CLASSES.get(name)
    if cls is None:
        return None
    params = parameters or {}
    if cls is EmaSmartStrategy:
        return EmaSmartStrategy(
            strategy_id=strategy_id or name, version=version, price_digits=price_digits,
            raw_parameters=params,
        )
    mapping = {**_COMMON_PARAMS, **_SPECIFIC_PARAMS.get(name, {})}
    kwargs: dict[str, Any] = {
        snake: params[camel] for camel, snake in mapping.items() if camel in params
    }
    return cls(
        strategy_id=strategy_id or name,
        version=version,
        price_digits=price_digits,
        **kwargs,
    )
