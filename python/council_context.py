"""
Compact, read-only views of app records for the Council DATA_PACKET.

The web chat and the command-line version both build their packet from these, so the Council sees the
same decisions, trades, alerts and news as the dashboard pages.
"""

from __future__ import annotations

import collections.abc
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional
from zoneinfo import ZoneInfo

ALERT_OUTCOME = "ALERT_FIRED"
MAX_DECISIONS = 10
MAX_TRADES = 10
MAX_ARMED_ALERTS = 30
MAX_FIRED_ALERTS = 10
FIRED_ALERT_WINDOW = timedelta(hours=48)
_TEXT_CAP = 180
_NY_TZ = ZoneInfo("America/New_York")
MIN_TIMING_SESSIONS = 30
MAX_BUYBACK_CHECKS = 3
TIMING_NOTE = (
    "When each holding usually hits its daily high (last ~60 sessions). Timing context only: a tendency, "
    "not a price target or a sell signal."
)
BUYBACK_NOTE = (
    "The Trade page's checklist for stocks sold today. ok=null means unknown. It has not been tested for "
    "profit, and passing every check is not a reason to buy on its own."
)

_TRADE_FIELDS = ("ticker", "side", "shares", "price_usd", "executed_at_utc", "realized_pnl_eur")
_ARMED_FIELDS = ("ticker", "metric", "op", "target", "target_ref", "label", "source")
_FIRED_FIELDS = ("ticker", "label", "severity", "source", "triggered_at_utc", "acknowledged")
_NEWS_FIELDS = ("headline", "summary", "catalyst_type", "sentiment_score", "processed_at")


def _rows(value: Any) -> List[Any]:
    if isinstance(value, collections.abc.Sequence) and not isinstance(value, (str, bytes)):
        return [r for r in value if isinstance(r, collections.abc.Mapping)]
    return []


def _text(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= _TEXT_CAP else text[: _TEXT_CAP - 1].rstrip() + "…"


def _pick(row: Any, fields: Iterable[str]) -> Dict[str, Any]:
    return {k: row[k] for k in fields if row.get(k) not in (None, "")}


def council_decisions(decision_log: Any) -> List[Any]:
    """Decision-log rows that are decisions. Fired alerts share the table and would crowd them out."""
    return [r for r in _rows(decision_log) if str(r.get("decision_outcome") or "").upper() != ALERT_OUTCOME]


def recent_decisions(decision_log: Any, limit: int = MAX_DECISIONS) -> List[Dict[str, Any]]:
    """The newest per-stock decisions, oldest first. Chat transcripts (AUTO_LOGGED) carry no decision."""
    rows = [r for r in council_decisions(decision_log) if str(r.get("decision_outcome") or "").upper() != "AUTO_LOGGED"]
    out = []
    for row in rows[-limit:]:
        entry = _pick(row, ("id", "ticker", "action_proposed", "decision_outcome", "trigger_context"))
        entry["timestamp_utc"] = row.get("timestamp_utc") or row.get("timestamp")
        out.append(entry)
    return out


def recent_trades(trades: Any, limit: int = MAX_TRADES) -> List[Dict[str, Any]]:
    """The Owner's newest recorded trades, newest first (as list_trades returns them), amounts as exact strings."""
    return [{k: str(v) for k, v in _pick(row, _TRADE_FIELDS).items()} for row in _rows(trades)[:limit]]


def alert_summary(payload: Any, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Alerts still armed, and those that fired in the last 48 hours (newest first)."""
    data = payload if isinstance(payload, collections.abc.Mapping) else {}
    cutoff = (now or datetime.now(timezone.utc)) - FIRED_ALERT_WINDOW
    armed = [_pick(r, _ARMED_FIELDS) for r in _rows(data.get("rules")) if r.get("enabled", True)]
    fired = []
    for event in _rows(data.get("events")):
        try:
            when = datetime.fromisoformat(str(event.get("triggered_at_utc")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is not None and when >= cutoff:
            fired.append((when, {**_pick(event, _FIRED_FIELDS), "message": _text(event.get("message"))}))
    fired.sort(key=lambda pair: pair[0], reverse=True)
    return {
        "armed_count": len(armed),
        "armed": armed[:MAX_ARMED_ALERTS],
        "fired_last_48h_count": len(fired),
        "fired_last_48h": [event for _, event in fired[:MAX_FIRED_ALERTS]],
    }


def intraday_timing(profiles: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """When holdings usually peak, and how far they usually drop after the morning high. No sell prices or scores."""
    fields = {
        "sessions": "sessions_analyzed",
        "median_high_et": "median_peak_time_et",
        "pct_highs_before_1030": "pct_peaking_before_1030",
        "usual_drop_after_morning_high_pct": "morning_drop_p50_pct",
    }
    stocks = {
        sym: {name: p[key] for name, key in fields.items() if p.get(key) is not None}
        for sym, p in profiles.items()
        if (p.get("sessions_analyzed") or 0) >= MIN_TIMING_SESSIONS
    }
    return {"note": TIMING_NOTE, "stocks": stocks} if stocks else None


def sold_today(trades: Any, now: datetime) -> List[str]:
    """Tickers with a recorded sale on this New York date, newest first."""
    today = now.astimezone(_NY_TZ).date()
    out: List[str] = []
    for row in _rows(trades):
        try:
            when = datetime.fromisoformat(str(row.get("executed_at_utc")).replace("Z", "+00:00"))
        except ValueError:
            continue
        sym = str(row.get("ticker") or "").strip().upper()
        if row.get("side") == "SELL" and when.tzinfo is not None and when.astimezone(_NY_TZ).date() == today:
            if sym and sym not in out:
                out.append(sym)
    return out


def news_grounding(grounding: Any, tickers: Any, headlines_only: bool = False) -> Dict[str, Dict[str, Any]]:
    """The background news check for stocks in this packet. Web text: `processed_at` says when it was checked."""
    source = grounding if isinstance(grounding, collections.abc.Mapping) else {}
    fields = [f for f in _NEWS_FIELDS if not (headlines_only and f == "summary")]
    out = {}
    for row in _rows(tickers):
        sym = str(row.get("ticker") or "").strip().upper()
        if isinstance(source.get(sym), collections.abc.Mapping):
            out[sym] = _pick(source[sym], fields)
    return out
