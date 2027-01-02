"""
Waiting Buy Evaluator.

A Council buy that waits for a price ("if above $130", "limit $115") is stored but not scored by the backtest.
This read-only report says whether the price later reached the stated level, and what the stock did next.

It reads daily bars, so it can say that a price was reached, never that an order was filled or a trade was made.
Its results are kept apart from the Council hit rate and are not fed to the Council.
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import date, time
from decimal import Decimal
import re
from statistics import median
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

try:
    from decision_backtester import (
        BENCHMARK_TICKER,
        BUY_SIDE_ACTIONS,
        _MORE_THAN_PRICE_RE,
        _adjusted_bar_value,
        _bar_adj_ratio,
        _benchmark_return_pct,
        _lookup_cached_history,
        _entry_timestamp,
        _extract_action_from_entry,
        _extract_ticker_from_entry,
        _final_bars,
        _flatten_decision_entries,
        _is_alert_decision_entry,
        _is_price_basis_mismatch,
        _parse_entry_datetime_ny,
        _parse_positive_decimal,
        _safe_float,
        _simultaneous_conflicts,
        _sort_key_utc,
        unscored_record_class,
        waiting_buy_reason,
    )
except ImportError:
    from python.decision_backtester import (
        BENCHMARK_TICKER,
        BUY_SIDE_ACTIONS,
        _MORE_THAN_PRICE_RE,
        _adjusted_bar_value,
        _bar_adj_ratio,
        _benchmark_return_pct,
        _lookup_cached_history,
        _entry_timestamp,
        _extract_action_from_entry,
        _extract_ticker_from_entry,
        _final_bars,
        _flatten_decision_entries,
        _is_alert_decision_entry,
        _is_price_basis_mismatch,
        _parse_entry_datetime_ny,
        _parse_positive_decimal,
        _safe_float,
        _simultaneous_conflicts,
        _sort_key_utc,
        unscored_record_class,
        waiting_buy_reason,
    )

WATCH_SESSIONS = 20  # an analysis window, not how long the Council meant the call to stand
HORIZONS: Tuple[Tuple[str, int], ...] = (("5d", 5), ("20d", 20))
MIN_SAMPLE = 20
MAX_ROWS = 200
_MARKET_OPEN, _MARKET_CLOSE = time(9, 30), time(16, 0)
_TOLERANCE = 1e-5  # adjusted bars carry float noise, so an exact touch may read a hair away from the level

OUTCOMES = (
    "PRICE_REACHED", "NOT_REACHED", "STOP_BEFORE_ENTRY", "STILL_WATCHING", "DECISION_DAY_UNCLEAR",
    "ALREADY_MET", "INVALIDATED_AT_CALL", "NOT_CHECKABLE", "NO_PRICE_HISTORY",
)
_FINISHED_OUTCOMES = ("PRICE_REACHED", "NOT_REACHED", "STOP_BEFORE_ENTRY")

_CLOSE_RE = re.compile(
    r"\bclos(?:es?|ing)\s+(?:back\s+)?(?:at\s+or\s+)?(?P<side>above|over|below|under)\b(?:\s+\$?\s?(?P<level>\d[\d,]*(?:\.\d+)?))?",
    re.IGNORECASE,
)

METHODOLOGY = {
    "watch_sessions": WATCH_SESSIONS,
    "price_reached_basis": "daily_range_or_open_reaches_the_stated_price_not_proof_of_a_fill",
    "after_reach_basis": "close_to_close_from_the_session_the_price_was_reached_stock_and_spy_alike",
    "reach_rate_basis": "only_calls_whose_full_watch_window_has_passed",
    "repeat_policy": "same_ticker_and_price_terms_count_once_until_the_first_is_resolved",
    "limitation": "only_the_stated_price_is_checked_and_calls_that_never_reached_it_differ_from_those_that_did",
}


class _Terms(NamedTuple):
    low: Optional[Decimal]  # the buy needs a price at or above this
    high: Optional[Decimal]  # and at or below this
    stop: Optional[Decimal]
    on_close: bool
    from_above: bool  # the price has to fall to get there


class _Bar(NamedTuple):
    open: float
    high: float
    low: float
    close: float


def _votes(entry: Dict[str, Any]) -> Dict[str, Any]:
    return entry["votes"] if isinstance(entry.get("votes"), dict) else {}


def _read_terms(entry: Dict[str, Any]) -> Tuple[Optional[_Terms], str, Optional[str]]:
    """(terms, outcome, reason) of a stored waiting buy. Terms are given only when daily prices can test it."""
    votes = _votes(entry)
    condition, state = votes.get("price_condition"), votes.get("trigger_state")
    if condition not in ("CONDITIONAL", "LIMIT"):
        return None, "NOT_CHECKABLE", "TERMS_UNCLEAR"
    if state == "CONDITION_MET":
        return None, "ALREADY_MET", None
    if state == "INVALIDATED":
        return None, "INVALIDATED_AT_CALL", None
    if state != "AWAITING_TRIGGER":
        return None, "NOT_CHECKABLE", "NO_QUOTE_AT_CALL" if state == "DATA_NOT_LIVE" else "NEEDS_MORE_THAN_PRICE"

    raw = votes.get("levels") if isinstance(votes.get("levels"), dict) else {}
    levels = {k: _parse_positive_decimal(raw[k]) for k in ("trigger", "limit", "max_price", "stop") if k in raw}
    spot = _parse_positive_decimal(votes.get("price"))
    op = votes.get("trigger_op")
    if spot is None or None in levels.values() or ("trigger" in levels and op not in (">=", "<=")):
        return None, "NOT_CHECKABLE", "TERMS_UNREADABLE"
    if condition == "CONDITIONAL" and "trigger" not in levels:
        return None, "NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"

    on_close = False
    if condition == "CONDITIONAL":
        # The row does not store conditions such as volume, so they are read from its text.
        text = str(entry.get("transcript_text") or "")
        if votes.get("text_truncated") or not text:
            return None, "NOT_CHECKABLE", "TEXT_INCOMPLETE"
        for m in _CLOSE_RE.finditer(text):
            level = _parse_positive_decimal((m.group("level") or "").replace(",", ""))
            if (m.group("side").lower() in ("above", "over")) == (op == ">="):
                # A close at another price (another stock, another level) is a condition these bars cannot prove.
                if level is None or level != levels["trigger"]:
                    return None, "NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"
                on_close = True
            elif level is None or level != levels.get("stop"):
                return None, "NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"
        if _MORE_THAN_PRICE_RE.search(_CLOSE_RE.sub(" ", text)):
            return None, "NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"

    low = levels["trigger"] if op == ">=" and "trigger" in levels else None
    caps = [levels[k] for k in ("limit", "max_price") if k in levels]
    if op == "<=" and "trigger" in levels:
        caps.append(levels["trigger"])
    high = min(caps) if caps else None
    if low is not None and high is not None and high < low:  # "if above $130, then limit $125" needs an order of events
        return None, "NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"
    from_above = high is not None and spot > high
    if not from_above and (low is None or spot >= low):
        return None, "NOT_CHECKABLE", "TERMS_UNREADABLE"
    stop = levels.get("stop")
    if stop is not None and stop >= (low if low is not None else high):
        stop = None
    return _Terms(low, high, stop, on_close, from_above), "", None


def _level_factor(df: Any, decision_pos: int, pos: int) -> Optional[float]:
    """Turns a price stated at `decision_pos` into the basis of the bar at `pos`, or None when that is unclear.

    Splits after the decision move a stated price; dividends do not. The bars carry both, so only the dividend
    part of the bar's own adjustment is applied to the level.
    """
    def _splits_after(start: int) -> float:
        total = 1.0
        if "Stock Splits" in df.columns:
            for raw in df["Stock Splits"].iloc[start + 1:]:
                split = _safe_float(raw)
                if split is not None and split > 0:
                    total *= split
        return total

    since_decision = _splits_after(decision_pos)
    ratio = _bar_adj_ratio(df, pos)
    if "Adj Close" in df.columns:
        return ratio if since_decision == 1.0 else None
    return ratio * _splits_after(pos) / since_decision


def _bar(df: Any, pos: int) -> Optional[_Bar]:
    values = [_adjusted_bar_value(df, pos, col) for col in ("Open", "High", "Low", "Close")]
    return None if None in values else _Bar(*values)


def _at_least(price: float, level: Optional[float]) -> bool:
    return level is None or price >= level * (1 - _TOLERANCE)


def _at_most(price: float, level: Optional[float]) -> bool:
    return level is None or price <= level * (1 + _TOLERANCE)


def _reach(bar: _Bar, low: Optional[float], high: Optional[float], on_close: bool) -> Optional[Tuple[float, str]]:
    """(price, how) when the bar reaches the stated range: at its close, at its open after a gap, or at the level."""
    if on_close:
        return (bar.close, "CLOSE") if _at_least(bar.close, low) and _at_most(bar.close, high) else None
    if not _at_least(bar.high, low) or not _at_most(bar.low, high):
        return None
    if not _at_least(bar.open, low):
        return low, "LEVEL"
    if not _at_most(bar.open, high):
        return high, "LEVEL"
    return bar.open, "OPEN"


def _pct(new: Optional[float], old: Optional[float]) -> Optional[float]:
    return round((new / old - 1.0) * 100.0, 2) if new and old else None


def _check(
    entry: Dict[str, Any], terms: _Terms, bars: Optional[Tuple[Any, List[date]]], spy_bars: Optional[Tuple[Any, List[date]]],
) -> Tuple[Dict[str, Any], Optional[date], bool]:
    """(result fields, date the setup was resolved, whether its full watch window has passed)."""
    decided = _parse_entry_datetime_ny(_entry_timestamp(entry))
    if bars is None or decided is None or decided.date() < bars[1][0]:
        return {"outcome": "NO_PRICE_HISTORY"}, decided.date() if decided else None, False
    df, dates = bars
    day, clock = decided.date(), decided.time()
    decision_pos = bisect_right(dates, day) - 1
    traded_that_day = dates[decision_pos] == day
    premarket = traded_that_day and clock < _MARKET_OPEN
    during_session = traded_that_day and _MARKET_OPEN <= clock < _MARKET_CLOSE
    # The decision-day close comes after a call made during the session, so a close condition includes that day.
    start = decision_pos if premarket or (during_session and terms.on_close) else decision_pos + 1
    finished = len(dates) - start >= WATCH_SESSIONS

    def _unclear(reason: str) -> Tuple[Dict[str, Any], Optional[date], bool]:
        return {"outcome": "NOT_CHECKABLE", "reason": reason}, day, False

    price = float(_parse_positive_decimal(_votes(entry).get("price")))
    decision_factor = _level_factor(df, decision_pos, decision_pos)
    if decision_factor is None or (traded_that_day and _is_price_basis_mismatch(df, decision_pos, price * decision_factor)):
        return _unclear("PRICE_BASIS_UNCLEAR")
    closes = lambda p: _adjusted_bar_value(df, p, "Close") if 0 <= p < len(dates) else None  # noqa: E731
    result: Dict[str, Any] = {
        "since_call_pct": {k: _pct(closes(decision_pos + n), price * decision_factor) for k, n in HORIZONS},
    }

    def _levels(pos: int) -> Optional[Tuple[Optional[float], ...]]:
        factor = _level_factor(df, decision_pos, pos)
        if factor is None:
            return None
        return tuple(float(x) * factor if x is not None else None for x in (terms.low, terms.high, terms.stop)) + (factor,)

    reached: Optional[Tuple[int, float, str, str]] = None  # position, price, how, stop state on that bar
    stop_before = False
    if during_session and not terms.on_close:
        # A daily bar cannot say whether its high or low came before the call. Only its close is known to be later.
        bar, lv = _bar(df, decision_pos), _levels(decision_pos)
        if bar is None or lv is None:
            return _unclear("BARS_INCOMPLETE")
        low, high, stop, _ = lv
        if _at_most(bar.close, high) if terms.from_above else _at_least(bar.close, low):
            state = "NO" if stop is None or not _at_most(bar.low, stop) else "YES" if _at_most(bar.close, stop) else "UNCLEAR"
            reached = (decision_pos, high if terms.from_above else low, "LEVEL", state)
        elif _at_most(bar.low, high) if terms.from_above else _at_least(bar.high, low):
            return {**result, "outcome": "DECISION_DAY_UNCLEAR"}, day, finished

    for pos in range(start, min(start + WATCH_SESSIONS, len(dates))) if reached is None else ():
        bar, lv = _bar(df, pos), _levels(pos)
        if bar is None or lv is None:
            return _unclear("BARS_INCOMPLETE")
        low, high, stop, _ = lv
        hit = _reach(bar, low, high, terms.on_close)
        # On the decision day itself the low may be older than the call; only its close is known to be later.
        if during_session and pos == decision_pos:
            stop_hit = stop is not None and _at_most(bar.close, stop)
        else:
            stop_hit = stop is not None and _at_most(bar.low, stop)
        # On a close-trigger bar, the trigger confirms only at the close, so any stop breach on that bar happened first.
        if stop_hit and (
            (terms.on_close and hit is not None)
            or (terms.from_above and (hit is None or terms.on_close or _at_most(bar.open, stop)))
        ):
            return {**result, "outcome": "STOP_BEFORE_ENTRY", "resolved_date": dates[pos].isoformat()}, dates[pos], finished
        if hit:
            # Falling to the level and on to the stop has one order. A breakout bar may have hit its stop first.
            same_day = "NO" if not stop_hit else "YES" if terms.from_above or hit[1] == "OPEN" else "UNCLEAR"
            reached = (pos, hit[0], hit[1], same_day)
            break
        stop_before = stop_before or stop_hit

    if reached is None:
        end = dates[start + WATCH_SESSIONS - 1] if finished else None
        return {**result, "outcome": "NOT_REACHED" if finished else "STILL_WATCHING"}, end, finished

    pos, at_price, how, stop_state = reached
    if terms.stop is None:
        stop_state = "NO_STOP_STATED"
    elif stop_state != "YES":
        later = range(pos + 1, min(pos + 1 + WATCH_SESSIONS, len(dates)))
        for p in later:
            bar, lv = _bar(df, p), _levels(p)
            if bar is not None and lv is not None and _at_most(bar.low, lv[2]):
                stop_state = "YES"
                break
        else:
            if stop_state == "NO" and len(later) < WATCH_SESSIONS:
                stop_state = "NOT_YET"
    after = {}
    for key, n in HORIZONS:
        if pos + n < len(dates):
            stock = _pct(closes(pos + n), closes(pos))
            spy = _benchmark_return_pct(spy_bars, dates[pos], dates[pos + n])
            after[key] = {
                "stock_pct": stock,
                "vs_spy_pct": round(stock - spy, 2) if stock is not None and spy is not None else None,
                "from_reached_price_pct": _pct(closes(pos + n), at_price),
            }
        else:
            after[key] = None
    result.update({
        "outcome": "PRICE_REACHED",
        "resolved_date": dates[pos].isoformat(),
        "sessions_to_reach": pos - start + 1 if pos >= start else 0,
        "reached_at": how,
        "reached_price": round(at_price / _levels(pos)[3], 4),
        "stop_after_reach": stop_state,
        "stop_level_crossed_before_reach": stop_before,
        "after_reach": after,
    })
    return result, dates[pos], finished


def _median(values: List[Optional[float]]) -> Optional[float]:
    """Median of the known values, or None while there are too few to mean anything."""
    known = [v for v in values if v is not None]
    return round(median(known), 2) if len(known) >= MIN_SAMPLE else None


def evaluate_waiting_buys(
    decision_log: Any, history_provider: Optional[Callable[[str], Any]] = None, limit: int = 50,
) -> Dict[str, Any]:
    """Whether each stored waiting buy later reached its price, newest first. Never writes and never scores."""
    raw = list(decision_log) if isinstance(decision_log, list) else []
    entries = [
        e for e in _flatten_decision_entries(raw)
        if not _is_alert_decision_entry(e) and unscored_record_class(e) is None
    ]
    entries.sort(key=lambda e: _sort_key_utc(_entry_timestamp(e)))
    conflicted, _ = _simultaneous_conflicts(entries)

    # Saved prices only, like the Entry Planner: a stock without them is reported as such, never downloaded.
    provider = history_provider or _lookup_cached_history
    cache: Dict[str, Optional[Tuple[Any, List[date]]]] = {}

    def _bars(symbol: str) -> Optional[Tuple[Any, List[date]]]:
        if symbol not in cache:
            cache[symbol] = _final_bars(provider(symbol))
        return cache[symbol]

    rows: List[Dict[str, Any]] = []
    finished_rows: List[Dict[str, Any]] = []
    open_setups: Dict[Tuple[Any, ...], Optional[date]] = {}  # setup -> date it was resolved, None while open
    repeats = beside_other_call = 0
    for e in entries:
        votes, action = _votes(e), _extract_action_from_entry(e)
        others = votes.get("other_actions")
        beside_other_call += sum(
            1 for o in (others if isinstance(others, list) else [])
            if isinstance(o, dict) and waiting_buy_reason(o.get("action"), o.get("price_condition"), o.get("trigger_state"))
        )
        ticker = _extract_ticker_from_entry(e)
        if (
            not ticker or id(e) in conflicted or action not in BUY_SIDE_ACTIONS
            or not waiting_buy_reason(action, votes.get("price_condition"), votes.get("trigger_state"))
        ):
            continue
        decided = _parse_entry_datetime_ny(_entry_timestamp(e))
        terms, outcome, reason = _read_terms(e)
        row: Dict[str, Any] = {
            "id": e.get("id"),
            "decided_date": decided.date().isoformat() if decided else None,
            "ticker": ticker,
            "action": action,
            "price_condition": votes.get("price_condition"),
            "levels": {
                k: v for k, v in (votes.get("levels") if isinstance(votes.get("levels"), dict) else {}).items()
                if k in ("trigger", "limit", "max_price", "stop")
            },
            "trigger_op": votes.get("trigger_op"),
            "price_at_call": _safe_float(votes.get("price")),
        }
        if terms is None:
            row.update({"outcome": outcome, "reason": reason})
        else:
            key = (ticker, terms.low, terms.high, terms.on_close)
            if key in open_setups and decided and (open_setups[key] is None or decided.date() <= open_setups[key]):
                repeats += 1
                continue
            result, resolved, finished = _check(e, terms, _bars(ticker), _bars(BENCHMARK_TICKER))
            # A call that could not be checked must not hide later calls for the same setup.
            if decided and result["outcome"] not in ("NO_PRICE_HISTORY", "NOT_CHECKABLE"):
                open_setups[key] = resolved
            row.update({"needs_close": terms.on_close, "reason": None, **result})
            if finished and row["outcome"] in _FINISHED_OUTCOMES:
                finished_rows.append(row)
        rows.append(row)

    reached = [r for r in finished_rows if r["outcome"] == "PRICE_REACHED"]
    missed = [r for r in finished_rows if r["outcome"] != "PRICE_REACHED"]
    reasons: Dict[str, int] = {}
    for r in rows:
        if r["outcome"] == "NOT_CHECKABLE":
            reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    spy_bars = cache.get(BENCHMARK_TICKER)
    return {
        "status": "ready",
        "basis": "price_checks_only_not_trades_and_not_part_of_the_hit_rate",
        "summary": {
            "waiting_buys": len(rows),
            "by_outcome": {o: sum(1 for r in rows if r["outcome"] == o) for o in OUTCOMES},
            "not_checkable_reasons": reasons,
            "repeats_left_out": repeats,
            "held_beside_another_call": beside_other_call,
            "finished_count": len(finished_rows),
            "finished_reached_count": len(reached),
            "finished_reached_within_5_sessions": sum(1 for r in reached if r["sessions_to_reach"] <= 5),
            "sample_is_small": len(finished_rows) < MIN_SAMPLE,
            "reach_rate_pct": (
                round(100.0 * len(reached) / len(finished_rows), 1) if len(finished_rows) >= MIN_SAMPLE else None
            ),
            "median_vs_spy_20d_after_reach_pct": _median([((r["after_reach"] or {}).get("20d") or {}).get("vs_spy_pct") for r in reached]),
            "median_20d_since_call_reached_pct": _median([r["since_call_pct"]["20d"] for r in reached]),
            "median_20d_since_call_not_reached_pct": _median([r["since_call_pct"]["20d"] for r in missed]),
        },
        "prices_through": spy_bars[1][-1].isoformat() if spy_bars else None,
        "methodology": dict(METHODOLOGY),
        "rows": rows[::-1][:max(1, min(MAX_ROWS, int(limit or 50)))],
    }
