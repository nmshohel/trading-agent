"""Per-instrument trading profiles (Gold, Silver, Bitcoin) for multi-symbol scanning.

Broker symbol names differ by account type (XAUUSD, XAUUSDc, XAUUSDm, ...), so a
profile is resolved from the symbol's base asset prefix rather than the exact name.
All price-based limits are in quote-currency price units (not points).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

AssetClass = Literal["GOLD", "SILVER", "CRYPTO", "OTHER"]


@dataclass(frozen=True)
class InstrumentProfile:
    asset_class: AssetClass
    display_name: str
    # Hard spread ceiling (price units). Gold falls back to the user's maxSpread setting.
    max_spread: Decimal | None
    # Max allowed price drift between proposal and execution (price units).
    # None -> use the user's maxDeviationPoints setting.
    max_deviation_price: Decimal | None
    allowed_sessions: tuple[str, ...]
    enforce_rollover: bool
    weekend_closed: bool
    # Instruments in the same group move together: never stack same-direction risk.
    correlation_group: str


GOLD_PROFILE = InstrumentProfile(
    asset_class="GOLD",
    display_name="Gold",
    max_spread=None,
    max_deviation_price=None,
    allowed_sessions=("LONDON", "NEW_YORK"),
    enforce_rollover=True,
    weekend_closed=True,
    correlation_group="METALS",
)

SILVER_PROFILE = InstrumentProfile(
    asset_class="SILVER",
    display_name="Silver",
    max_spread=Decimal("0.060"),
    max_deviation_price=Decimal("0.050"),
    allowed_sessions=("LONDON", "NEW_YORK"),
    enforce_rollover=True,
    weekend_closed=True,
    correlation_group="METALS",
)

CRYPTO_PROFILE = InstrumentProfile(
    asset_class="CRYPTO",
    display_name="Bitcoin",
    max_spread=Decimal("35.00"),
    max_deviation_price=Decimal("25.00"),
    allowed_sessions=("ALL",),
    enforce_rollover=False,
    weekend_closed=False,
    correlation_group="CRYPTO",
)

OTHER_PROFILE = InstrumentProfile(
    asset_class="OTHER",
    display_name="Other",
    max_spread=None,
    max_deviation_price=None,
    allowed_sessions=("LONDON", "NEW_YORK"),
    enforce_rollover=True,
    weekend_closed=True,
    correlation_group="OTHER",
)


def resolve_instrument_profile(symbol: str) -> InstrumentProfile:
    """Resolve the trading profile from a broker symbol (e.g. XAUUSDc -> Gold)."""
    s = symbol.upper()
    if s.startswith("XAU") or s.startswith("GOLD"):
        return GOLD_PROFILE
    if s.startswith("XAG") or s.startswith("SILVER"):
        return SILVER_PROFILE
    if s.startswith("BTC") or s.startswith("XBT"):
        return CRYPTO_PROFILE
    return OTHER_PROFILE


def effective_max_spread(profile: InstrumentProfile, settings_max_spread: Decimal) -> Decimal:
    """Profile ceiling when defined, else the user-configured maxSpread setting."""
    return profile.max_spread if profile.max_spread is not None else settings_max_spread


def effective_deviation_points(
    profile: InstrumentProfile, settings_points: int, point: Decimal
) -> int:
    """Convert the profile's price-unit drift allowance into broker points."""
    if profile.max_deviation_price is None or point <= 0:
        return settings_points
    return max(settings_points, int((profile.max_deviation_price / point).to_integral_value()))
