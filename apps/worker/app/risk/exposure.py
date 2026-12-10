"""Cross-symbol exposure guards for multi-instrument trading."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.market.instruments import resolve_instrument_profile

ORDER_TYPE_BUY = 0


@dataclass(frozen=True)
class OpenExposure:
    symbol: str
    direction: str  # BUY / SELL


def bot_exposures(positions: list[Any], magic_number: int) -> list[OpenExposure]:
    """Convert raw MT5 positions into bot-managed exposures (filtered by magic number)."""
    out: list[OpenExposure] = []
    for pos in positions:
        if int(getattr(pos, "magic", 0)) != int(magic_number):
            continue
        pos_type = int(getattr(pos, "type", ORDER_TYPE_BUY))
        out.append(
            OpenExposure(
                symbol=str(getattr(pos, "symbol", "")),
                direction="BUY" if pos_type == ORDER_TYPE_BUY else "SELL",
            )
        )
    return out


def correlated_blocked_directions(
    symbol: str, exposures: list[OpenExposure]
) -> set[str]:
    """Directions blocked on `symbol` because a correlated instrument already holds them.

    Gold and Silver share the METALS group: an open Gold BUY blocks a new Silver BUY
    (it would double the same macro bet), while an opposite-direction trade is allowed.
    """
    group = resolve_instrument_profile(symbol).correlation_group
    blocked: set[str] = set()
    for exp in exposures:
        if exp.symbol == symbol:
            continue
        if resolve_instrument_profile(exp.symbol).correlation_group == group:
            blocked.add(exp.direction)
    return blocked
