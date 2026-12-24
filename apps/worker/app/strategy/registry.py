"""Registry of multi-symbol (Gold / Silver / BTC) M15/M5-analysis, M3-entry strategies.

Order = priority when several strategies trigger on the same symbol & candle:
only the first proposal per symbol per scan cycle is created.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.strategy.base import BaseStrategy
from app.strategy.cisd_v1 import CisdV1Strategy
from app.strategy.crt_v1 import CrtV1Strategy
from app.strategy.ema_20_low_high import Ema20LowHighStrategy
from app.strategy.ema_21_144 import Ema21144Strategy
from app.strategy.ict_killzone_v1 import (
    IctKillzone15RStrategy,
    IctKillzoneGold1RStrategy,
    IctKillzoneV1Strategy,
)
from app.strategy.smc_scalper_v1 import SmcScalperV1Strategy
from app.strategy.turtle_soup_v1 import TurtleSoupV1Strategy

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
    "smc_scalper_v1": {
        "emaFast": "ema_fast",
        "emaMid": "ema_mid",
        "emaSlow": "ema_slow",
        "m5PullbackBars": "m5_pullback_bars",
        "poiLookback": "poi_lookback",
        "m3TriggerLookback": "m3_trigger_lookback",
        "discountLevel": "discount_level",
    },
    "cisd_v1": {
        "triggerLookback": "trigger_lookback",
        "minRun": "min_run",
        "sweepLookback": "sweep_lookback",
        "requireBias": "require_bias",
    },
    "turtle_soup_v1": {
        "sweepWindow": "sweep_window",
        "maxSweepAtr": "max_sweep_atr",
        "swingBars": "swing_bars",
    },
    "ict_killzone_v1": {
        "killzones": "killzones",
        "requireBias": "require_bias",
        "sweepWindowM5": "sweep_window_m5",
        "maxSweepAtr": "max_sweep_atr",
        "mssLookbackM5": "mss_lookback_m5",
        "maxSetupAgeM5": "max_setup_age_m5",
        "entryMode": "entry_mode",
        "targetMode": "target_mode",
        "maxRewardRisk": "max_reward_risk",
        "usePdLevel": "use_pd_level",
        "oteMin": "ote_min",
        "requireDiscount": "require_discount",
        "useSwingLevel": "use_swing_level",
        "rejectionClose": "rejection_close",
        "symbols": "symbols",
    },
    "Ema-21-144": {
        "emaFast": "ema_fast",
        "emaSlow": "ema_cross_slow",
        "stopBufferAtr": "stop_buffer_atr",
        "minStopAtr": "min_stop_atr",
        "symbols": "symbols",
    },
    "Ema-20-Low-High": {
        "emaPeriod": "ema_period",
        "stopBufferAtr": "stop_buffer_atr",
        "minStopAtr": "min_stop_atr",
        "freshBreak": "fresh_break",
        "m15Trend": "m15_trend",
        "sessions": "sessions",
        "symbols": "symbols",
    },
    "crt_v1": {
        "minRangeAtr": "min_range_atr",
        "maxRangeAtr": "max_range_atr",
        "maxSweepFrac": "max_sweep_frac",
    },
}

STRATEGY_CLASSES: dict[str, Callable[..., BaseStrategy]] = {
    "ict_killzone_gold_1r": IctKillzoneGold1RStrategy,
    "ict_killzone_1_5r": IctKillzone15RStrategy,
    "ict_killzone_v1": IctKillzoneV1Strategy,
    "Ema-21-144": Ema21144Strategy,
    "Ema-20-Low-High": Ema20LowHighStrategy,
    "smc_scalper_v1": SmcScalperV1Strategy,
    "cisd_v1": CisdV1Strategy,
    "turtle_soup_v1": TurtleSoupV1Strategy,
    "crt_v1": CrtV1Strategy,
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

for _model in ("ict_killzone_gold_1r", "ict_killzone_1_5r"):
    _SPECIFIC_PARAMS[_model] = _SPECIFIC_PARAMS["ict_killzone_v1"]
