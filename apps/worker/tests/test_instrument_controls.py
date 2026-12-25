"""Owner settings: per-instrument trading on/off and allowed sessions."""

from __future__ import annotations

from app.market.instruments import (
    CRYPTO_PROFILE,
    GOLD_PROFILE,
    SILVER_PROFILE,
    instrument_controls,
)


def test_missing_settings_fall_back_to_the_profile() -> None:
    assert instrument_controls(GOLD_PROFILE, None) == (True, ("LONDON", "NEW_YORK"))
    assert instrument_controls(GOLD_PROFILE, {"rolloverStartUtc": "21:00"}) == (
        True,
        ("LONDON", "NEW_YORK"),
    )
    assert instrument_controls(CRYPTO_PROFILE, {"instruments": {}}) == (True, ("ALL",))


def test_instrument_can_be_switched_off() -> None:
    cfg = {"instruments": {"CRYPTO": {"enabled": False, "sessions": ["ALL"]}}}
    assert instrument_controls(CRYPTO_PROFILE, cfg) == (False, ("ALL",))
    assert instrument_controls(GOLD_PROFILE, cfg) == (True, ("LONDON", "NEW_YORK"))


def test_sessions_come_from_settings_in_canonical_order() -> None:
    cfg = {"instruments": {"GOLD": {"enabled": True, "sessions": ["new_york", "ASIAN"]}}}
    assert instrument_controls(GOLD_PROFILE, cfg) == (True, ("ASIAN", "NEW_YORK"))


def test_london_new_york_overlap_can_be_picked() -> None:
    cfg = {"instruments": {"GOLD": {"enabled": True, "sessions": ["LONDON_NY_OVERLAP"]}}}
    assert instrument_controls(GOLD_PROFILE, cfg) == (True, ("LONDON_NY_OVERLAP",))


def test_bad_values_are_ignored() -> None:
    cfg = {
        "instruments": {
            "GOLD": {"enabled": "yes", "sessions": ["MOON"]},
            "SILVER": "off",
        }
    }
    assert instrument_controls(GOLD_PROFILE, cfg) == (True, ("LONDON", "NEW_YORK"))
    assert instrument_controls(SILVER_PROFILE, cfg) == (True, ("LONDON", "NEW_YORK"))
    assert instrument_controls(GOLD_PROFILE, {"instruments": ["GOLD"]}) == (
        True,
        ("LONDON", "NEW_YORK"),
    )
