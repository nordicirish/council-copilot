"""Merton size limits for the Research page: the largest share of the portfolio each holding's risk supports.

weight = beta x market premium / (risk aversion x volatility^2), one stock at a time. Past returns are not
used, because two years of prices cannot measure them. Display only: nothing here reaches the Council, sizes
an order or changes a rule.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional

try:
    from portfolio_risk import MARKET_TICKER, YEAR_SESSIONS, daily_closes
except ImportError:
    from python.portfolio_risk import MARKET_TICKER, YEAR_SESSIONS, daily_closes

LOOKBACK_SESSIONS = 500
MIN_SESSIONS = 120
MARKET_PREMIUM_PCT = 5.0
RISK_AVERSION = 3.0


def cash_in_usd(ssot: Any, fx: Any) -> Optional[float]:
    """Cash at the live rate, or None when the cash or the rate is unknown."""
    state = ssot if isinstance(ssot, Mapping) else {}
    if state.get("unallocated_cash_eur") is None and isinstance(state.get("mutable_state"), Mapping):
        state = state["mutable_state"]
    try:
        cash = float(state["unallocated_cash_eur"]) * float(fx["rate"])
    except (KeyError, TypeError, ValueError):
        return None
    return cash if math.isfinite(cash) and cash >= 0 else None


def _limit(closes: Any, market: Any) -> Optional[Dict[str, Any]]:
    pair = closes.to_frame("stock").join(market.rename("market"), how="inner").pct_change().dropna()
    if len(pair) < MIN_SESSIONS:
        return None
    variance, market_variance = float(pair["stock"].var()), float(pair["market"].var())
    if not (variance > 0 and market_variance > 0):
        return None
    beta = float(pair["stock"].cov(pair["market"])) / market_variance
    yearly = variance * YEAR_SESSIONS
    weight = max(0.0, beta) * MARKET_PREMIUM_PCT / 100 / (RISK_AVERSION * yearly)
    return {
        "limit_pct": round(min(weight, 1.0) * 100, 1),
        "beta": round(beta, 2),
        "annual_volatility_pct": round(math.sqrt(yearly) * 100, 0),
        "sessions": len(pair),
    }


def compute_size_limits(positions: Any, history_map: Mapping[str, Any], cash_usd: Optional[float]) -> Dict[str, Any]:
    """One row per holding, furthest above its limit first. ``current_pct`` is a share of holdings plus cash."""
    market = daily_closes(history_map.get(MARKET_TICKER), LOOKBACK_SESSIONS)
    if market is None:
        return {"available": False, "reason": "No S&P 500 price history yet."}
    values: Dict[str, Optional[float]] = {}
    for pos in positions or []:
        value = (pos.get("valuation") or {}).get("market_value_usd")
        values[str(pos.get("ticker") or "").strip().upper()] = float(value) if value else None
    # One missing price or unknown cash makes every share wrong, so none is shown.
    known = cash_usd is not None and bool(values) and all(values.values())
    total = sum(values.values()) + cash_usd if known else None

    rows: List[Dict[str, Any]] = []
    not_measured: List[str] = []
    for ticker, value in values.items():
        closes = daily_closes(history_map.get(ticker), LOOKBACK_SESSIONS)
        measured = _limit(closes, market) if closes is not None else None
        if measured is None:
            not_measured.append(ticker)
            continue
        rows.append({"ticker": ticker, "current_pct": round(value / total * 100, 1) if total else None, **measured})
    if not rows:
        return {"available": False, "reason": "No holding has enough price history yet.", "not_measured": not_measured}
    rows.sort(key=lambda r: (r["limit_pct"] - (r["current_pct"] or 0.0), r["ticker"]))
    return {
        "available": True,
        "as_of": market.index[-1].isoformat(),
        "market_premium_pct": MARKET_PREMIUM_PCT,
        "risk_aversion": RISK_AVERSION,
        "min_sessions": MIN_SESSIONS,
        "holdings": rows,
        "not_measured": not_measured,
    }
