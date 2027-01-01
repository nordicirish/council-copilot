"""Age of the SPY gamma reading, shown to the Council and the Entry Opportunity Planner.

Reports only: MANDATE_48 and every other gate decide without it. An old reading never counts as
checked, and never lifts an active buy freeze.
"""

import math
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Mapping, Optional

# Max age of fetched option chains. fetch_stocks.GEX_REFRESH_TTL_SECONDS is this value.
GEX_MAX_AGE_SECONDS = 1800
# A fetch time this far in the future is a clock fault, not a fresh reading.
_MAX_CLOCK_SKEW_SECONDS = 60

_VETO_STAYS = "An active MANDATE_48 freeze stays in force."
_NOTES = {
    "OLD": "Option data is past its age limit: state its age and do not report the MANDATE_48 check as clear. " + _VETO_STAYS,
    "UNKNOWN_AGE": "Option data has no proven age: do not report the MANDATE_48 check as clear. " + _VETO_STAYS,
    "NOT_USED": "SPY has no usable price quote, so the automatic MANDATE_48 check could not use its gamma: do not report the check as clear.",
    "MISSING": "No SPY option data: NEUTRAL / 0 is a placeholder, so MANDATE_48 was not checked: do not report the check as clear.",
}


def _number(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return num if num.is_finite() else None


def epoch_to_utc_iso(epoch: Any) -> Optional[str]:
    """Epoch seconds as a UTC ISO-8601 time, or None when it is not a usable time."""
    num = _number(epoch)
    if num is None or num <= 0:
        return None
    try:
        return datetime.fromtimestamp(float(num), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _utc_iso_to_epoch(value: Any) -> Optional[float]:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def spy_gamma_reading(regime: Mapping[str, Any], fetched_at: Any, max_age_sec: Any, now_ts: float) -> Dict[str, Any]:
    """Whether SPY has a gamma reading and how old its option chains are. An age that cannot be proven is never current."""
    # The feed fills in 0 / NEUTRAL when SPY has no options data, so that pair is not a reading.
    posture = str(regime.get("spy_dealer_posture") or "").strip().upper()
    net_gex = _number(regime.get("spy_net_gex"))
    if posture not in ("LONG_GAMMA", "SHORT_GAMMA") and (net_gex is None or net_gex == 0):
        return {"status": "MISSING", "as_of_utc": None}
    as_of, max_age = epoch_to_utc_iso(fetched_at), _number(max_age_sec)
    age = float(now_ts) - float(fetched_at) if as_of is not None else None
    if age is None or max_age is None or max_age <= 0 or age < -_MAX_CLOCK_SKEW_SECONDS:
        return {"status": "UNKNOWN_AGE", "as_of_utc": None}
    return {"status": "CURRENT" if age < float(max_age) else "OLD", "as_of_utc": as_of}


def council_spy_gamma_reading(regime: Mapping[str, Any], spy_row: Mapping[str, Any], now_ts: float) -> Dict[str, Any]:
    """The reading's age for Council data.

    `regime` is the classified regime MANDATE_48 is decided from, so a reading the veto did not use is never
    called current. `spy_row` supplies the fetch time published with SPY's posture.
    """
    fetched = _utc_iso_to_epoch(spy_row.get("gex_fetched_at_utc"))
    reading = spy_gamma_reading(regime, fetched, GEX_MAX_AGE_SECONDS, now_ts)
    if reading["status"] == "MISSING":
        raw = {"spy_dealer_posture": spy_row.get("dealer_posture"), "spy_net_gex": spy_row.get("net_gex_total")}
        unused = spy_gamma_reading(raw, fetched, GEX_MAX_AGE_SECONDS, now_ts)
        if unused["status"] != "MISSING":
            reading = {"status": "NOT_USED", "as_of_utc": unused["as_of_utc"]}
    known = fetched is not None and reading["as_of_utc"] is not None
    reading["age_minutes"] = max(0, math.floor((float(now_ts) - fetched) / 60)) if known else None
    reading["max_age_minutes"] = GEX_MAX_AGE_SECONDS // 60
    if reading["status"] in _NOTES:
        reading["note"] = _NOTES[reading["status"]]
    return reading
