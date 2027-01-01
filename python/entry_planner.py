"""
Entry Opportunity Planner (Read-Only Advisory Layer — Phase 4.1).

Bridges the gap between a conditional Council buy (`BUY`, `ADD`, `ACCUMULATE`) reaching
its stated price condition and a trader deciding whether an entry remains worth reviewing
at the current market price.

Strict invariants:
- Strictly read-only: zero DB/disk/network writes, zero mutations of inputs, zero alert
  arming, zero order placement, zero Council prompt/hit-rate injection.
- Two orthogonal layers:
    1. Setup trigger state (`planner_state`): DATA_INSUFFICIENT_OR_STALE, INVALIDATED
       (permanent structural only), TRIGGER_REACHED_UNCONFIRMED, POTENTIALLY_STALE,
       TRIGGER_CONFIRMED, TRIGGER_NOT_REACHED.
    2. Gate overlay (`gate_overlay`): CLEAR, CAPPED, BLOCKED_BY_GATE — derived directly
       from authoritative analytics services so transient execution gates never falsely
       mark an unreached setup as permanently invalidated.
- `stop_level_crossed_before_reach == True` remains an advisory warning only (Owner decision).
- Exact Decimal arithmetic for levels, drift, stop/target distances, R:R, Nordea friction,
  and pure split adjustment (`F_split` on unfiltered history, never dividend adjustment).
- Never invents chase-%, R:R, or expiry thresholds, and never synthesizes targets from Fib.
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from zoneinfo import ZoneInfo

try:
    from analytics_engine import _classify_watchlist_setup, _is_ticker_valid_and_fresh, _thaw
    from audit_logger import redact_secrets
    from broker_fees import (
        CURRENCY_FEE,
        EUR_OMXH_ROUND_TRIP_PCT,
        NORDEA_US_FEES,
        ROUND_TRIP_SPREAD,
        get_level as get_nordea_level,
    )
    from decision_backtester import (
        BUY_SIDE_ACTIONS,
        SELL_SIDE_ACTIONS,
        _entry_timestamp,
        _extract_action_from_entry,
        _extract_ticker_from_entry,
        _flatten_decision_entries,
        _is_alert_decision_entry,
        _lookup_cached_history as cached_history_provider,
        _parse_entry_datetime_ny,
        _parse_positive_decimal,
        _safe_float,
        _simultaneous_conflicts,
        _sort_key_utc,
        unscored_record_class,
        waiting_buy_reason,
    )
    from lesson_memory import redact_balances
    from portfolio_risk import MARKET_TICKER, daily_closes
    from sec_edgar import DILUTION_FORMS, FILINGS_TTL_SEC, _is_within_72h
    from size_limits import LOOKBACK_SESSIONS, _limit as compute_merton_limit
    from thresholds import (
        MACRO_CALENDAR_TIER1_HOURS,
        VIX_BULL_QUIET_CEILING,
        VIX_FEAR_THRESHOLD,
        VWAP_EXECUTION_BLOCK,
    )
    from waiting_buy_evaluator import MAX_ROWS as WB_MAX_ROWS, WATCH_SESSIONS, evaluate_waiting_buys
except ImportError:
    from python.analytics_engine import _classify_watchlist_setup, _is_ticker_valid_and_fresh, _thaw
    from python.audit_logger import redact_secrets
    from python.broker_fees import (
        CURRENCY_FEE,
        EUR_OMXH_ROUND_TRIP_PCT,
        NORDEA_US_FEES,
        ROUND_TRIP_SPREAD,
        get_level as get_nordea_level,
    )
    from python.decision_backtester import (
        BUY_SIDE_ACTIONS,
        SELL_SIDE_ACTIONS,
        _entry_timestamp,
        _extract_action_from_entry,
        _extract_ticker_from_entry,
        _flatten_decision_entries,
        _is_alert_decision_entry,
        _lookup_cached_history as cached_history_provider,
        _parse_entry_datetime_ny,
        _parse_positive_decimal,
        _safe_float,
        _simultaneous_conflicts,
        _sort_key_utc,
        unscored_record_class,
        waiting_buy_reason,
    )
    from python.lesson_memory import redact_balances
    from python.portfolio_risk import MARKET_TICKER, daily_closes
    from python.sec_edgar import DILUTION_FORMS, FILINGS_TTL_SEC, _is_within_72h
    from python.size_limits import LOOKBACK_SESSIONS, _limit as compute_merton_limit
    from python.thresholds import (
        MACRO_CALENDAR_TIER1_HOURS,
        VIX_BULL_QUIET_CEILING,
        VIX_FEAR_THRESHOLD,
        VWAP_EXECUTION_BLOCK,
    )
    from python.waiting_buy_evaluator import MAX_ROWS as WB_MAX_ROWS, WATCH_SESSIONS, evaluate_waiting_buys

PLANNER_STATES: Tuple[str, ...] = (
    "TRIGGER_CONFIRMED",
    "TRIGGER_REACHED_UNCONFIRMED",
    "TRIGGER_NOT_REACHED",
    "POTENTIALLY_STALE",
    "INVALIDATED",
    "DATA_INSUFFICIENT_OR_STALE",
)
_STATE_PRIORITY: Dict[str, int] = {st: idx for idx, st in enumerate(PLANNER_STATES)}

_INFORMATIONAL_VETO_RULES = frozenset({"IEF_YIELD_ALERT"})
_INFORMATIONAL_VETO_ACTIONS = frozenset({"YIELDS_RISING_RISK"})
_STOP_INVALIDATION_OUTCOMES = frozenset({"INVALIDATED_AT_CALL", "STOP_BEFORE_ENTRY"})
_UNCHECKABLE_WB_OUTCOMES = frozenset({"NOT_CHECKABLE", "DECISION_DAY_UNCLEAR", "NO_PRICE_HISTORY"})
_NEGATION_ACTIONS = frozenset({"AVOID", "REJECT"}) | SELL_SIDE_ACTIONS

_Q2 = Decimal("0.01")
_Q4 = Decimal("0.0001")
_HUNDRED = Decimal("100")
_ONE = Decimal("1")
_ENH_119_ATR_MULT = Decimal("1.5")
_MAX_LIMIT = 100
_DEFAULT_LIMIT = 25
_COUNCIL_REPLY_SOURCE = "chat_recommendation"
_MAX_CALL_TEXT_CHARS = 500
_MAX_CALL_TEXT_SCAN = 2000  # bounds the redaction patterns on very long stored text


def _dec(val: Any) -> Optional[Decimal]:
    """Parse finite Decimal (rejecting bools/NaN/Inf), or None."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    try:
        d = Decimal(str(val).strip())
    except Exception:
        return None
    return d if d.is_finite() else None


def _pos_dec(val: Any) -> Optional[Decimal]:
    d = _dec(val)
    return d if d is not None and d > 0 else None


def _q2(val: Optional[Decimal]) -> Optional[Decimal]:
    return val.quantize(_Q2, rounding=ROUND_HALF_UP) if val is not None and val.is_finite() else None


def _q4(val: Optional[Decimal]) -> Optional[Decimal]:
    return val.quantize(_Q4, rounding=ROUND_HALF_UP) if val is not None and val.is_finite() else None


def _canonical_iso_utc(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or s.endswith("-00:00"):
        return None
    iso = f"{s[:-1]}+00:00" if s.endswith(("Z", "z")) else s
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_utc_dt(raw: Any) -> Optional[datetime]:
    canon = _canonical_iso_utc(raw)
    if canon is None:
        return None
    try:
        return datetime.fromisoformat(canon[:-1] + "+00:00")
    except ValueError:
        return None


def _votes(entry: Mapping[str, Any]) -> Dict[str, Any]:
    raw = entry.get("votes")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _plan_key(entry: Mapping[str, Any], ticker: str, action: str, ts: str) -> str:
    row_id = entry.get("id")
    if isinstance(row_id, int) and not isinstance(row_id, bool) and row_id > 0:
        return f"id:{row_id}"
    sid = str(entry.get("session_id") or "").strip()
    return f"row:{sid}|{ticker}|{action}|{ts}"


def _is_blocking_veto(veto: Any) -> bool:
    if not isinstance(veto, Mapping):
        return False
    rid = str(veto.get("rule_id") or "").strip().upper()
    act = str(veto.get("action") or "").strip().upper()
    return rid not in _INFORMATIONAL_VETO_RULES and act not in _INFORMATIONAL_VETO_ACTIONS


_NY_TZ = ZoneInfo("America/New_York")


def _extract_unfiltered_dates_and_splits(df: Any) -> Tuple[List[date], List[Any]]:
    """Return date-sorted `(dates, raw_splits)` converted to America/New_York (includes today if present)."""
    if df is None or getattr(df, "empty", True):
        return [], []
    cols = getattr(df, "columns", ())
    if "Stock Splits" not in cols:
        return [], []
    idx = getattr(df, "index", None)
    if idx is None or len(idx) == 0:
        return [], []
    pairs: List[Tuple[date, Any]] = []
    splits_col = df["Stock Splits"].tolist()
    for ts, raw_split in zip(idx, splits_col):
        if not hasattr(ts, "date"):
            return [], []
        tzinfo = getattr(ts, "tzinfo", None)
        if tzinfo is not None:
            bar_date = ts.astimezone(_NY_TZ).date()
        else:
            bar_date = ts.date()
        pairs.append((bar_date, raw_split))
    pairs.sort(key=lambda item: item[0])
    return [p[0] for p in pairs], [p[1] for p in pairs]


def _compute_split_factor(
    df: Any,
    decided_date: Optional[date],
) -> Tuple[Optional[Decimal], Optional[str]]:
    """Pure cumulative split factor strictly after `decided_date` on unfiltered history.

    Returns `(F_split, error_code)`:
    - `F_split` divides decision-day raw levels AND `reached_price` to align to live quotes.
    - Never applies dividend ratios.
    - Fails closed (`None, "PRICE_BASIS_UNCLEAR"`) when `"Adj Close"` is present alongside
      post-decision splits because adjusted-vs-raw basis cannot be proven unambiguously.
    - Fails closed (`None, "NO_PRICE_HISTORY"`) without history back to the decision, since a split could be missed.
    """
    if df is None or getattr(df, "empty", True):
        return None, "NO_PRICE_HISTORY"
    if decided_date is None:
        return _ONE, None
    cols = getattr(df, "columns", ())
    dates, raw_splits = _extract_unfiltered_dates_and_splits(df)
    if not dates:
        return _ONE, None
    decision_pos = bisect_right(dates, decided_date) - 1
    if decision_pos < 0:
        return None, "NO_PRICE_HISTORY"
    factor = _ONE
    has_split = False
    for raw in raw_splits[decision_pos + 1:]:
        split_d = _pos_dec(raw)
        if split_d is not None and split_d != _ONE:
            factor *= split_d
            has_split = True
    if has_split and "Adj Close" in cols:
        return None, "PRICE_BASIS_UNCLEAR"
    return factor, None


def _extract_live_quote(
    ticker_row: Optional[Mapping[str, Any]],
    market_status: str,
) -> Tuple[str, Dict[str, Any], List[str]]:
    """Snapshot-pure quote extraction with explicit mode separation.

    Never reads mutable caches, never substitutes wall-clock time for missing `observation_time`,
    and distinguishes `LIVE_RTH`, `EXTENDED_HOURS`, `MARKET_CLOSED_REFERENCE`, and `UNAVAILABLE`.
    """
    reasons: List[str] = []
    if ticker_row is None:
        return "UNAVAILABLE", {
            "price": None,
            "price_validity": "UNAVAILABLE",
            "freshness": "UNAVAILABLE",
            "observation_time": None,
            "price_source": None,
            "market_status": market_status,
        }, ["UNTRACKED_IN_LIVE_FEED"]

    row = dict(ticker_row)
    validity = str(row.get("price_validity") or "UNAVAILABLE").strip().upper()
    freshness = str(row.get("freshness") or "UNAVAILABLE").strip().upper()
    obs_iso = _canonical_iso_utc(row.get("observation_time"))
    px = _pos_dec(row.get("price"))
    reg_close = _pos_dec(row.get("regular_close"))
    src = row.get("price_source")

    if _is_ticker_valid_and_fresh(row) and obs_iso is not None and px is not None:
        if market_status == "OPEN":
            mode = "LIVE_RTH"
        elif market_status in ("PRE-MARKET", "AFTER-HOURS"):
            mode = "EXTENDED_HOURS"
        else:
            mode = "MARKET_CLOSED_REFERENCE"
            reasons.append("MARKET_CLOSED_REFERENCE")
        return mode, {
            "price": _q4(px),
            "price_validity": validity,
            "freshness": freshness,
            "observation_time": obs_iso,
            "price_source": src,
            "market_status": market_status,
        }, reasons

    if market_status == "CLOSED" and validity == "VALID" and freshness == "HISTORICAL":
        ref_px = px if px is not None else reg_close
        if ref_px is not None:
            return "MARKET_CLOSED_REFERENCE", {
                "price": _q4(ref_px),
                "price_validity": validity,
                "freshness": freshness,
                "observation_time": obs_iso,
                "price_source": src or "regular_close",
                "market_status": market_status,
            }, ["MARKET_CLOSED_REFERENCE"]

    reasons.append("LIVE_QUOTE_UNAVAILABLE" if px is None else f"QUOTE_{freshness}")
    return "UNAVAILABLE", {
        "price": _q4(px) if px is not None else None,
        "price_validity": validity,
        "freshness": freshness,
        "observation_time": obs_iso,
        "price_source": src,
        "market_status": market_status,
    }, reasons


def _round_trip_leg_rate(ticker: str, nordea_level: int) -> Tuple[Decimal, Decimal]:
    """Return `(one_leg_rate_fraction, round_trip_pct_floor)` for the active Nordea tier."""
    if ticker.endswith(".HE"):
        rt_pct = _dec(EUR_OMXH_ROUND_TRIP_PCT) or Decimal("0.25")
        return (rt_pct / _HUNDRED / Decimal("2")), _q2(rt_pct) or Decimal("0.25")
    lvl = nordea_level if nordea_level in NORDEA_US_FEES else 1
    rate, _ = NORDEA_US_FEES[lvl]
    leg = rate + CURRENCY_FEE + (ROUND_TRIP_SPREAD / Decimal("2"))
    rt_pct = (Decimal("2") * leg) * _HUNDRED
    return leg, _q2(rt_pct) or Decimal("0")


def _cached_sec_dilution(
    ticker: str,
    sec_cache: Optional[Mapping[str, Any]],
    now_ts: float,
) -> str:
    """Strictly read-only ENH_117 check against already-cached SEC filings.

    Reads the real `sec_edgar_cache.json` shape (`{"cached_at": ts, "result": {"dilution_warning_72h": bool, "filings": [...]}}`)
    with fallback to legacy keys (`"data"`, `"dilution_warning"`), and checks `FILINGS_TTL_SEC` so stale entries
    report `UNCHECKED_CACHE_STALE` instead of remaining active indefinitely.
    Never calls `sec_edgar.fetch_recent_sec_filings()` (no network, no disk write).
    """
    if not isinstance(sec_cache, Mapping):
        return "UNCHECKED_NOT_CACHED"
    tickers_map = sec_cache.get("tickers")
    if not isinstance(tickers_map, Mapping):
        return "UNCHECKED_NOT_CACHED"
    entry = tickers_map.get(ticker)
    if not isinstance(entry, Mapping):
        return "UNCHECKED_NOT_CACHED"
    cached_at = _safe_float(entry.get("cached_at"))
    if cached_at is not None and (now_ts - cached_at) > float(FILINGS_TTL_SEC):
        return "UNCHECKED_CACHE_STALE"
    if isinstance(entry.get("result"), Mapping):
        payload = entry["result"]
    elif isinstance(entry.get("data"), Mapping):
        payload = entry["data"]
    else:
        payload = entry
    warn = payload.get("dilution_warning_72h")
    if warn is None:
        warn = payload.get("dilution_warning")
    if warn is True:
        return "DILUTION_VETO"
    filings = payload.get("filings")
    if isinstance(filings, list):
        for f in filings:
            if not isinstance(f, Mapping):
                continue
            form = str(f.get("form") or "").upper()
            fdate = str(f.get("filing_date") or f.get("date") or "")
            if form in DILUTION_FORMS and fdate and _is_within_72h(fdate, now_ts):
                return "DILUTION_VETO"
        return "CLEAR"
    if warn is False:
        return "CLEAR"
    return "UNCHECKED_NOT_CACHED"


def _compute_drift(
    spot: Optional[Decimal],
    adj_levels: Mapping[str, Optional[Decimal]],
    reached_price_adj: Optional[Decimal],
    atr_14: Optional[Decimal],
) -> Dict[str, Any]:
    """Exact Decimal price deterioration / drift against call, stated levels, and reached price."""
    def _delta(anchor: Optional[Decimal]) -> Optional[Dict[str, Any]]:
        if spot is None or anchor is None or anchor <= 0:
            return None
        usd = spot - anchor
        pct = (usd / anchor) * _HUNDRED
        atr_mult = (usd / atr_14) if (atr_14 is not None and atr_14 > 0) else None
        return {
            "anchor": _q4(anchor),
            "delta_usd": _q4(usd),
            "delta_pct": _q2(pct),
            "delta_atr": _q2(atr_mult),
        }

    caps = [adj_levels[k] for k in ("limit", "max_price") if adj_levels.get(k) is not None]
    high_cap = min(caps) if caps else None
    # None means unknown (no stated cap, or no quote), which is not the same as "not breached".
    cap_breached = (spot > high_cap) if (spot is not None and high_cap is not None) else None
    over_cap_pct = _q2(((spot - high_cap) / high_cap) * _HUNDRED) if (cap_breached and high_cap and spot) else None

    return {
        "vs_call": _delta(adj_levels.get("price_at_call")),
        "vs_trigger": _delta(adj_levels.get("trigger")),
        "vs_limit": _delta(adj_levels.get("limit")),
        "vs_max_price": _delta(adj_levels.get("max_price")),
        "vs_reached": _delta(reached_price_adj),
        "cap_price": _q4(high_cap),
        "cap_breached": cap_breached,
        "over_cap_pct": over_cap_pct,
    }


def _cap_applies(cap_price: Optional[Decimal], breakout_price: Optional[Decimal], wb_outcome: str) -> Optional[bool]:
    """Whether the stated cap is an entry ceiling for this call right now.

    A pullback / LIMIT buy waits for the price to fall to its limit, so trading above it is normal until the limit
    has been reached. None when no comparable cap is known, when it is not known whether a pullback was reached, or
    when the cap is below the breakout ("above $130, then limit $125"), which is a later limit and not a maximum.
    """
    if cap_price is None or (breakout_price is not None and cap_price < breakout_price):
        return None
    if breakout_price is not None or wb_outcome in ("PRICE_REACHED", "ALREADY_MET"):
        return True
    return None if wb_outcome in _UNCHECKABLE_WB_OUTCOMES else False


def _compute_risk_reward(
    spot: Optional[Decimal],
    adj_levels: Mapping[str, Optional[Decimal]],
    atr_14: Optional[Decimal],
    leg_rate: Decimal,
    rt_pct_floor: Decimal,
) -> Dict[str, Any]:
    """Exact Decimal downside, upside to stated T1 target, gross & net-of-Nordea-friction R:R.

    Never fabricates a target from Fib/resistance levels.
    """
    stop = adj_levels.get("stop")
    target = adj_levels.get("target")
    orig_anchor = None
    orig_basis = None
    for key in ("trigger", "limit", "max_price"):
        if adj_levels.get(key) is not None:
            orig_anchor = adj_levels[key]
            orig_basis = key
            break

    breakeven = (spot * (_ONE + leg_rate) / (_ONE - leg_rate)) if (spot is not None and spot > 0 and leg_rate < _ONE) else None
    out: Dict[str, Any] = {
        "risk_usd": None,
        "risk_pct": None,
        "stop_atr_mult": None,
        "enh_119_stop_exceeded": False,
        "reward_usd": None,
        "reward_pct": None,
        "target_label": "T1 (stated)" if target is not None else None,
        "rr_curr": None,
        "rr_net": None,
        "rr_orig": None,
        "rr_delta": None,
        "orig_basis": orig_basis,
        "rr_status": "UNAVAILABLE",
        "friction_round_trip_pct": rt_pct_floor,
        "excludes_min_fee_floor": True,
        "clears_friction_hurdle": None,
        "breakeven_price_usd": _q4(breakeven),
    }
    if spot is None or spot <= 0:
        return out

    if stop is not None:
        risk_usd = spot - stop
        out["risk_usd"] = _q4(risk_usd)
        out["risk_pct"] = _q2((risk_usd / spot) * _HUNDRED)
        if atr_14 is not None and atr_14 > 0 and risk_usd > 0:
            stop_atr = risk_usd / atr_14
            out["stop_atr_mult"] = _q2(stop_atr)
            out["enh_119_stop_exceeded"] = bool(stop_atr > _ENH_119_ATR_MULT)

    if target is not None:
        reward_usd = target - spot
        out["reward_usd"] = _q4(reward_usd)
        out["reward_pct"] = _q2((reward_usd / spot) * _HUNDRED)
        reward_net = reward_usd - leg_rate * (spot + target)
        out["clears_friction_hurdle"] = bool(reward_net > 0)

    if stop is not None and spot <= stop:
        out["rr_status"] = "STOP_BREACHED"
        return out
    if target is not None and spot >= target:
        out["rr_status"] = "TARGET_ALREADY_EXCEEDED"
        return out
    if target is None:
        out["rr_status"] = "NO_TARGET_STATED"
        return out
    if stop is None:
        out["rr_status"] = "NO_STOP_STATED"
        return out

    risk_usd = spot - stop
    reward_usd = target - spot
    if risk_usd > 0 and reward_usd > 0:
        rr_curr = reward_usd / risk_usd
        reward_net = reward_usd - leg_rate * (spot + target)
        risk_net = risk_usd + leg_rate * (spot + stop)
        rr_net = (reward_net / risk_net) if (reward_net > 0 and risk_net > 0) else None
        out["rr_curr"] = _q2(rr_curr)
        out["rr_net"] = _q2(rr_net)
        out["rr_status"] = "OK"
        if orig_anchor is not None and target > orig_anchor > stop:
            rr_orig = (target - orig_anchor) / (orig_anchor - stop)
            out["rr_orig"] = _q2(rr_orig)
            out["rr_delta"] = _q2(rr_curr - rr_orig)
    return out


def _build_plain_summary(
    ticker: str,
    state: str,
    quote_mode: str,
    spot: Optional[Decimal],
    drift: Mapping[str, Any],
    rr: Mapping[str, Any],
    gate_overlay: Mapping[str, Any],
    adj_levels: Mapping[str, Optional[Decimal]],
    portfolio_ctx: Mapping[str, Any],
    advisory_warnings: Sequence[str],
    levels_comparable: bool = True,
) -> str:
    parts: List[str] = []
    no_quote = spot is None or quote_mode == "UNAVAILABLE"
    if no_quote:
        parts.append(f"Live quote unavailable for {ticker} — cannot check current drift or stop distance.")
    else:
        px_lbl = "Last close" if quote_mode == "MARKET_CLOSED_REFERENCE" else "Spot"
        drift_trig = drift.get("vs_trigger") or drift.get("vs_limit")
        if drift_trig and drift_trig.get("delta_pct") is not None:
            anchor_name = "trigger" if drift.get("vs_trigger") else "limit"
            sign = "+" if drift_trig["delta_pct"] > 0 else ""
            parts.append(f"{px_lbl} ${spot:.2f} is {sign}{drift_trig['delta_pct']}% vs ${drift_trig['anchor']:.2f} {anchor_name}.")
        else:
            parts.append(f"{px_lbl} ${spot:.2f}.")
        if drift.get("cap_applies") and drift.get("cap_breached"):
            parts.append(f"Above stated max ${drift['cap_price']:.2f}.")
    if not levels_comparable:
        parts.append("Stated prices not compared: price history or split basis is unavailable.")

    if state == "INVALIDATED":
        parts.append("Setup structurally invalidated — do not treat as active.")
    elif state == "TRIGGER_REACHED_UNCONFIRMED":
        parts.append("Price condition touched but not yet confirmed under current session rules.")
    elif state == "POTENTIALLY_STALE":
        parts.append("Setup context appears stale or drifted — re-verify before considering.")
    elif state == "TRIGGER_CONFIRMED":
        parts.append("Price condition confirmed (not an order or fill; live re-verification still required).")

    if adj_levels.get("stop") is not None and no_quote:
        parts.append(f"Stop ${adj_levels['stop']:.2f}.")
    elif adj_levels.get("stop") is not None and rr.get("risk_pct") is not None:
        if rr["risk_pct"] > 0:
            parts.append(f"Stop ${adj_levels['stop']:.2f} (−{abs(rr['risk_pct'])}%).")
        else:
            parts.append(f"At or below stop ${adj_levels['stop']:.2f}.")
    elif adj_levels.get("stop") is None and levels_comparable:
        parts.append("No stop stated.")

    if rr.get("rr_status") == "NO_TARGET_STATED":
        parts.append("No target stated (upside and R:R not calculated).")
    elif rr.get("rr_curr") is not None and not no_quote:
        net_txt = f", net {rr['rr_net']}x" if rr.get("rr_net") is not None else ""
        parts.append(f"R:R to T1 {rr['rr_curr']}x{net_txt}.")

    g_status = gate_overlay.get("status")
    if g_status == "BLOCKED_BY_GATE":
        parts.append("Blocked by active risk/entry gate(s).")
    elif g_status == "CAPPED" and gate_overlay.get("size_cap") is not None:
        cap_pct = int(round(float(gate_overlay["size_cap"]) * 100))
        parts.append(f"New buys capped at {cap_pct}%.")
    unchecked = [_UNCHECKED_GATE_NAMES.get(rid, "another entry rule") for rid in gate_overlay.get("unchecked_gates") or ()]
    if unchecked:
        parts.append(f"Not checked (data unavailable): {', '.join(unchecked)}.")

    if portfolio_ctx.get("weight_pct") is not None:
        parts.append(f"Held {portfolio_ctx['weight_pct']}% weight.")
    if "STOP_LEVEL_CROSSED_BEFORE_REACH" in advisory_warnings:
        parts.append("Advisory: stop was crossed on an earlier session pre-reach.")
    return " ".join(parts)


def _match_journal_buys(
    ticker: str,
    decided_dt: Optional[datetime],
    trades: Sequence[Any],
) -> Tuple[bool, Optional[str]]:
    """True only when a `BUY` fill occurred strictly at or after the call timestamp."""
    if decided_dt is None:
        return False, None
    best_ts: Optional[str] = None
    for tr in trades or ():
        if not isinstance(tr, Mapping):
            continue
        if str(tr.get("ticker") or "").strip().upper() != ticker:
            continue
        if str(tr.get("side") or "").strip().upper() != "BUY":
            continue
        exec_raw = tr.get("executed_at_utc") or tr.get("timestamp_utc")
        exec_dt = _parse_utc_dt(exec_raw)
        if exec_dt is None or exec_dt < decided_dt:
            continue
        canon = _canonical_iso_utc(exec_raw)
        if best_ts is None or (canon and canon > best_ts):
            best_ts = canon
    return (best_ts is not None), best_ts


def _build_regime_diff(
    votes: Mapping[str, Any],
    live_regime: str,
    live_vix: Optional[Decimal],
    live_blocking_veto_ids: Set[str],
) -> Dict[str, Any]:
    dec_regime = str(votes.get("regime") or "").strip().upper()
    if not dec_regime:
        ev = votes.get("market_evidence")
        if isinstance(ev, Mapping) and isinstance(ev.get("macro_context"), Mapping):
            dec_regime = str(ev["macro_context"].get("regime") or "").strip().upper()
    dec_regime = dec_regime or "UNAVAILABLE"

    dec_vix = _pos_dec(votes.get("vix_at_eval"))
    if dec_vix is None:
        ev = votes.get("market_evidence")
        if isinstance(ev, Mapping) and isinstance(ev.get("macro_context"), Mapping):
            vix_obj = ev["macro_context"].get("vix")
            if isinstance(vix_obj, Mapping):
                dec_vix = _pos_dec(vix_obj.get("spot"))

    dec_vetoes_raw = votes.get("active_vetoes")
    dec_vetoes: Optional[Set[str]] = (
        {str(v).strip().upper() for v in dec_vetoes_raw if str(v).strip()}
        if isinstance(dec_vetoes_raw, list)
        else None
    )

    vix_delta = _q2(live_vix - dec_vix) if (live_vix is not None and dec_vix is not None) else None
    crossed_18 = bool(
        live_vix is not None
        and dec_vix is not None
        and ((dec_vix < Decimal(str(VIX_BULL_QUIET_CEILING))) != (live_vix < Decimal(str(VIX_BULL_QUIET_CEILING))))
    )
    crossed_20 = bool(
        live_vix is not None
        and dec_vix is not None
        and ((dec_vix >= Decimal(str(VIX_FEAR_THRESHOLD))) != (live_vix >= Decimal(str(VIX_FEAR_THRESHOLD))))
    )
    new_vetoes = sorted(live_blocking_veto_ids - dec_vetoes) if dec_vetoes is not None else sorted(live_blocking_veto_ids)
    regime_changed = bool(
        dec_regime not in ("", "UNAVAILABLE", "UNKNOWN")
        and live_regime not in ("", "UNAVAILABLE", "UNKNOWN")
        and dec_regime != live_regime
    )

    return {
        "decision_regime": dec_regime,
        "current_regime": live_regime or "UNAVAILABLE",
        "regime_changed": regime_changed,
        "decision_vix": _q2(dec_vix),
        "current_vix": _q2(live_vix),
        "vix_delta": vix_delta,
        "crossed_vix_18": crossed_18,
        "crossed_vix_20": crossed_20,
        "decision_active_vetoes": sorted(dec_vetoes) if dec_vetoes is not None else None,
        "new_blocking_vetoes": new_vetoes,
        "decision_time_macro_shield": "UNAVAILABLE",
        "decision_time_a3_state": "UNAVAILABLE",
    }


_UNCHECKED_GATE_NAMES = {
    "ENH_72": "volatility veto",
    "MANDATE_48": "SPY gamma veto",
    "A-3": "rates and credit cap",
}


def _spy_gamma_reading(
    regime_obj: Mapping[str, Any], fetched_at: Any, max_age_sec: Any, now_ts: float
) -> Dict[str, Any]:
    """Whether SPY has a gamma reading and how old its option chains are. An age that cannot be proven is never current."""
    # The feed fills in 0 / NEUTRAL when SPY has no options data, so that pair is not a reading.
    posture = str(regime_obj.get("spy_dealer_posture") or "").strip().upper()
    net_gex = _dec(regime_obj.get("spy_net_gex"))
    if posture not in ("LONG_GAMMA", "SHORT_GAMMA") and (net_gex is None or net_gex == 0):
        return {"status": "MISSING", "as_of_utc": None}
    fetched, max_age = _pos_dec(fetched_at), _pos_dec(max_age_sec)
    age = float(Decimal(str(now_ts)) - fetched) if fetched is not None else None
    if age is None or max_age is None or age < -60:
        return {"status": "UNKNOWN_AGE", "as_of_utc": None}
    as_of = datetime.fromtimestamp(float(fetched), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"status": "CURRENT" if age < float(max_age) else "OLD", "as_of_utc": as_of}


def _unchecked_gates(
    regime_obj: Mapping[str, Any], new_buy_limits: Mapping[str, Any], active_veto_ids: Set[str], spy_gamma_status: str
) -> List[Dict[str, Any]]:
    """Global buy rules that could not be evaluated for lack of data. Reports only; never changes a gate.

    A veto that fired is a complete answer, even if another of its inputs is missing. It also stays in force
    when the SPY gamma reading is old: missing fresh data must never lift a buy freeze.
    """
    out: List[Dict[str, Any]] = []
    vol_missing = [name for name in ("VIX", "VVIX") if _pos_dec(regime_obj.get(name.lower())) is None]
    if vol_missing and "ENH_72" not in active_veto_ids:
        out.append({"rule_id": "ENH_72", "missing_inputs": vol_missing})

    if spy_gamma_status != "CURRENT" and "MANDATE_48" not in active_veto_ids:
        missing = "SPY options data" if spy_gamma_status == "MISSING" else "recent SPY options data"
        out.append({"rule_id": "MANDATE_48", "missing_inputs": [missing]})

    unknown = new_buy_limits.get("unknown_inputs")
    if not isinstance(unknown, (list, tuple)) or "rates_credit_stress" in unknown:
        out.append({"rule_id": "A-3", "missing_inputs": ["rates and credit data"]})
    return out


def _recorded_call(raw_entry: Optional[Mapping[str, Any]], wb_row: Mapping[str, Any], votes: Mapping[str, Any]) -> Dict[str, Any]:
    """Provenance and wording of the stored call, for the Owner to read. Never parsed for trading terms here.

    The wording is given only when the decision id matches exactly, so one call can never show another's text.
    """
    out = {"from_council_reply": votes.get("source") == _COUNCIL_REPLY_SOURCE, "text": None, "text_truncated": False}
    row_id = wb_row.get("id")
    if raw_entry is None or row_id is None or str(raw_entry.get("id")) != str(row_id):
        return out
    stored = str(raw_entry.get("transcript_text") or "")
    text = redact_balances(str(redact_secrets(stored[:_MAX_CALL_TEXT_SCAN]))).strip()
    if text:
        out["text"] = text[:_MAX_CALL_TEXT_CHARS]
        out["text_truncated"] = bool(votes.get("text_truncated")) or len(text) > _MAX_CALL_TEXT_CHARS or len(stored) > _MAX_CALL_TEXT_SCAN
    return out


def _find_raw_entry_for_wb_row(
    wb_row: Mapping[str, Any],
    candidates_by_id: Mapping[str, Mapping[str, Any]],
    fallback_buckets: Mapping[Tuple[str, str, str], List[Mapping[str, Any]]],
) -> Optional[Mapping[str, Any]]:
    rid = wb_row.get("id")
    if rid is not None and not isinstance(rid, bool) and str(rid) in candidates_by_id:
        return candidates_by_id[str(rid)]
    key = (str(wb_row.get("decided_date") or ""), str(wb_row.get("ticker") or ""), str(wb_row.get("action") or ""))
    bucket = fallback_buckets.get(key) or []
    return bucket[0] if bucket else None


def evaluate_entry_opportunities(
    decision_log: Any,
    *,
    live_state: Optional[Mapping[str, Any]] = None,
    analytics_bundle: Optional[Mapping[str, Any]] = None,
    ssot: Optional[Mapping[str, Any]] = None,
    fx_rate: Optional[Any] = None,
    trades: Optional[Sequence[Any]] = None,
    pending_proposals: Optional[Sequence[Any]] = None,
    sector_status: Optional[Mapping[str, Any]] = None,
    sec_cache: Optional[Mapping[str, Any]] = None,
    history_provider: Optional[Callable[[str], Any]] = None,
    limit: int = _DEFAULT_LIMIT,
    include_closed_outcomes: bool = True,
    now_utc: Optional[datetime] = None,
    spy_gamma_fetched_at: Optional[float] = None,
    spy_gamma_max_age_sec: Optional[float] = None,
) -> Dict[str, Any]:
    """Build the read-only Entry Opportunity Planner payload. Zero writes, zero side effects.

    `spy_gamma_fetched_at` is the epoch time SPY's option chains were fetched; without it the gamma rule is unchecked.
    """
    now_dt = now_utc.astimezone(timezone.utc) if isinstance(now_utc, datetime) else datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()

    raw_live = _thaw(live_state) if isinstance(live_state, Mapping) else {}
    market_status = str(raw_live.get("status") or "UNKNOWN").strip().upper() or "UNKNOWN"
    raw_meta = raw_live.get("_meta") if isinstance(raw_live.get("_meta"), Mapping) else {}
    as_of_utc = _canonical_iso_utc(raw_meta.get("timestamp_utc"))

    live_by_ticker: Dict[str, Dict[str, Any]] = {}
    for row in raw_live.get("tickers") or ():
        if isinstance(row, Mapping) and row.get("ticker"):
            live_by_ticker[str(row["ticker"]).strip().upper()] = dict(row)

    bundle = analytics_bundle if isinstance(analytics_bundle, Mapping) else {}
    regime_obj = bundle.get("regime") if isinstance(bundle.get("regime"), Mapping) else {}
    live_regime = str(regime_obj.get("volatility_state") or "UNAVAILABLE").strip().upper()
    live_vix = _pos_dec(regime_obj.get("vix"))
    permissibility = regime_obj.get("strategy_permissibility") if isinstance(regime_obj.get("strategy_permissibility"), Mapping) else {}

    global_vetoes = [v for v in (bundle.get("global_vetoes") or ()) if isinstance(v, Mapping)]
    blocking_global_vetoes = [v for v in global_vetoes if _is_blocking_veto(v)]
    blocking_global_ids = {str(v.get("rule_id") or "GLOBAL_VETO").strip().upper() for v in blocking_global_vetoes}

    new_buy_limits = bundle.get("new_buy_limits") if isinstance(bundle.get("new_buy_limits"), Mapping) else {}
    spy_gamma = _spy_gamma_reading(regime_obj, spy_gamma_fetched_at, spy_gamma_max_age_sec, now_ts)
    unchecked_gates = _unchecked_gates(regime_obj, new_buy_limits, blocking_global_ids, spy_gamma["status"])
    global_size_cap = _pos_dec(new_buy_limits.get("size_cap"))
    blocked_setups = {str(s).strip().upper() for s in (new_buy_limits.get("blocked_setups") or ()) if str(s).strip()}
    binding_rule = new_buy_limits.get("binding_rule")

    macro_cal = bundle.get("macro_calendar") if isinstance(bundle.get("macro_calendar"), Mapping) else {}
    next_ev = macro_cal.get("next_event") if isinstance(macro_cal.get("next_event"), Mapping) else {}
    hours_away = _dec(next_ev.get("hours_away"))
    macro_tier1_active = bool(hours_away is not None and hours_away <= Decimal(str(MACRO_CALENDAR_TIER1_HOURS)))

    # Portfolio cash & exposure context (exact Decimal; None when FX or cash missing)
    ssot_state = ssot if isinstance(ssot, Mapping) else {}
    if ssot_state.get("unallocated_cash_eur") is None and isinstance(ssot_state.get("mutable_state"), Mapping):
        ssot_state = ssot_state["mutable_state"]
    cash_eur = _dec(ssot_state.get("unallocated_cash_eur"))
    if cash_eur is not None and cash_eur < 0:
        cash_eur = None
    fx_dec = _pos_dec(fx_rate)
    cash_usd = (cash_eur * fx_dec) if (cash_eur is not None and fx_dec is not None) else None

    held_weights: Dict[str, Optional[float]] = {}
    for pos in bundle.get("positions") or ():
        if isinstance(pos, Mapping) and pos.get("ticker"):
            sym = str(pos["ticker"]).strip().upper()
            held_weights[sym] = _safe_float(pos.get("weight_pct"))
    pr = bundle.get("portfolio_risk") if isinstance(bundle.get("portfolio_risk"), Mapping) else {}
    if pr.get("available"):
        for h in pr.get("holdings") or ():
            if isinstance(h, Mapping) and h.get("ticker"):
                sym = str(h["ticker"]).strip().upper()
                if held_weights.get(sym) is None:
                    held_weights[sym] = _safe_float(h.get("weight_pct"))

    pending_prop_tickers: Set[str] = set()
    for prop in pending_proposals or ():
        if not isinstance(prop, Mapping):
            continue
        for pos_chg in prop.get("positions") or ():
            if isinstance(pos_chg, Mapping) and pos_chg.get("ticker"):
                pending_prop_tickers.add(str(pos_chg["ticker"]).strip().upper())

    ticker_sectors = (
        sector_status.get("ticker_sectors")
        if isinstance(sector_status, Mapping) and isinstance(sector_status.get("ticker_sectors"), Mapping)
        else {}
    )
    sector_weights: Dict[str, float] = {}
    for sym, wt in held_weights.items():
        if wt is None:
            continue
        sec_info = ticker_sectors.get(sym) if isinstance(ticker_sectors.get(sym), Mapping) else {}
        sec_name = str(sec_info.get("sector") or "").strip()
        if sec_name:
            sector_weights[sec_name] = round(sector_weights.get(sec_name, 0.0) + float(wt), 1)

    nordea_level = get_nordea_level()
    _, default_us_rt_pct = _round_trip_leg_rate("SPY", nordea_level)

    # Filter decision_log identically to waiting_buy_evaluator, while keeping NEGATED_BUY in the timeline
    # so a later "DO NOT BUY" row invalidates an earlier open waiting buy.
    raw_list = list(decision_log) if isinstance(decision_log, list) else []
    non_alert = [e for e in _flatten_decision_entries(raw_list) if not _is_alert_decision_entry(e)]
    non_alert.sort(key=lambda e: _sort_key_utc(_entry_timestamp(e)))
    cleaned = [e for e in non_alert if unscored_record_class(e) is None]
    conflicted, _ = _simultaneous_conflicts(cleaned)

    by_id: Dict[str, Mapping[str, Any]] = {}
    fallback_buckets: Dict[Tuple[str, str, str], List[Mapping[str, Any]]] = {}
    ticker_timeline: Dict[str, List[Tuple[datetime, str]]] = {}

    for e in non_alert:
        t = _extract_ticker_from_entry(e)
        rec_cls = unscored_record_class(e)
        a = "NEGATED_BUY" if rec_cls == "negated_buy" else _extract_action_from_entry(e)
        ts_raw = _entry_timestamp(e)
        sort_dt = _sort_key_utc(ts_raw)
        if t and id(e) not in conflicted and (rec_cls is None or rec_cls == "negated_buy"):
            ticker_timeline.setdefault(t, []).append((sort_dt, a))
        if rec_cls is not None:
            continue
        decided = _parse_entry_datetime_ny(ts_raw)
        rid = e.get("id")
        if rid is not None and not isinstance(rid, bool):
            by_id[str(rid)] = e
        d_iso = decided.date().isoformat() if decided else ""
        fallback_buckets.setdefault((d_iso, t, a), []).append(e)

    # Cache-only by default: a miss is reported as missing data and never fetched.
    provider = history_provider or cached_history_provider
    hist_cache: Dict[str, Any] = {}

    def _get_hist(sym: str) -> Any:
        if sym not in hist_cache:
            hist_cache[sym] = provider(sym)
        return hist_cache[sym]

    # Reuse waiting_buy_evaluator untouched for daily-bar outcome + repeat collapsing
    wb = evaluate_waiting_buys(raw_list, history_provider=_get_hist, limit=WB_MAX_ROWS)
    wb_rows = list(wb.get("rows") or [])
    spy_closes = daily_closes(_get_hist(MARKET_TICKER), LOOKBACK_SESSIONS) if wb_rows else None
    benchmark_status = "NOT_REQUIRED" if not wb_rows else ("UNAVAILABLE" if spy_closes is None else "AVAILABLE")

    candidates: List[Dict[str, Any]] = []
    mode_counts: Dict[str, int] = {"LIVE_RTH": 0, "EXTENDED_HOURS": 0, "MARKET_CLOSED_REFERENCE": 0, "UNAVAILABLE": 0}
    for wb_row in wb_rows:
        raw_entry = _find_raw_entry_for_wb_row(wb_row, by_id, fallback_buckets)
        ticker = str(wb_row.get("ticker") or "").strip().upper()
        action = str(wb_row.get("action") or "").strip().upper()
        votes = _votes(raw_entry) if raw_entry is not None else {}
        ts_raw = _entry_timestamp(raw_entry) if raw_entry is not None else (wb_row.get("decided_date") or "")
        decided_utc_iso = _canonical_iso_utc(ts_raw)
        decided_utc_dt = _parse_utc_dt(ts_raw)
        decided_ny = _parse_entry_datetime_ny(ts_raw)
        decided_date = decided_ny.date() if decided_ny is not None else None
        plan_key = _plan_key(raw_entry or wb_row, ticker, action, str(ts_raw or ""))

        raw_votes_levels = votes.get("levels") if isinstance(votes.get("levels"), Mapping) else {}
        wb_levels = wb_row.get("levels") if isinstance(wb_row.get("levels"), Mapping) else {}
        raw_levels: Dict[str, Optional[Decimal]] = {
            "price_at_call": _pos_dec(votes.get("price") if votes.get("price") is not None else wb_row.get("price_at_call")),
            "trigger": _pos_dec(raw_votes_levels.get("trigger") or wb_levels.get("trigger")),
            "limit": _pos_dec(raw_votes_levels.get("limit") or wb_levels.get("limit")),
            "max_price": _pos_dec(raw_votes_levels.get("max_price") or wb_levels.get("max_price")),
            "stop": _pos_dec(raw_votes_levels.get("stop") or wb_levels.get("stop")),
            "target": _pos_dec(raw_votes_levels.get("target")),
        }

        df = _get_hist(ticker)
        split_factor, split_err = _compute_split_factor(df, decided_date)
        adj_levels: Dict[str, Optional[Decimal]] = {
            k: (_q4(v / split_factor) if (v is not None and split_factor is not None) else None)
            for k, v in raw_levels.items()
        }
        reached_raw = _pos_dec(wb_row.get("reached_price"))
        reached_adj = _q4(reached_raw / split_factor) if (reached_raw is not None and split_factor is not None) else None

        trigger_op = wb_row.get("trigger_op")
        low_adj = adj_levels["trigger"] if trigger_op == ">=" and adj_levels["trigger"] is not None else None
        caps = [adj_levels[k] for k in ("limit", "max_price") if adj_levels[k] is not None]
        if trigger_op == "<=" and adj_levels["trigger"] is not None:
            caps.append(adj_levels["trigger"])
        high_adj = min(caps) if caps else None

        live_row = live_by_ticker.get(ticker)
        quote_mode, quote_obj, quote_reasons = _extract_live_quote(live_row, market_status)
        mode_counts[quote_mode] = mode_counts.get(quote_mode, 0) + 1
        spot = quote_obj["price"]
        atr_14 = _pos_dec(live_row.get("atr")) if isinstance(live_row, Mapping) else None

        leg_rate, rt_pct_floor = _round_trip_leg_rate(ticker, nordea_level)
        drift = _compute_drift(spot, adj_levels, reached_adj, atr_14)
        rr = _compute_risk_reward(spot, adj_levels, atr_14, leg_rate, rt_pct_floor)
        if split_factor is None:
            rr["rr_status"] = "UNAVAILABLE"  # the stop and target may be stated, but are not comparable
        if quote_mode == "UNAVAILABLE":
            drift["cap_breached"] = drift["over_cap_pct"] = None

        # Superseding calls on the same ticker after this call (including NEGATED_BUY)
        superseded_neg = False
        superseded_buy = False
        call_sort_dt = _sort_key_utc(ts_raw)
        for later_dt, later_act in ticker_timeline.get(ticker, ()):
            if later_dt <= call_sort_dt:
                continue
            if later_act in _NEGATION_ACTIONS or later_act == "NEGATED_BUY":
                superseded_neg = True
            elif later_act in BUY_SIDE_ACTIONS:
                superseded_buy = True

        regime_diff = _build_regime_diff(votes, live_regime, live_vix, blocking_global_ids)
        wb_outcome = str(wb_row.get("outcome") or "")
        stop_after = wb_row.get("stop_after_reach")
        needs_close = bool(wb_row.get("needs_close"))
        spot_in_range = bool(
            spot is not None
            and (low_adj is not None or high_adj is not None)
            and (low_adj is None or spot >= low_adj)
            and (high_adj is None or spot <= high_adj)
        )

        # Layer 1: Deterministic 6-state setup state machine (strict priority)
        reason_codes: List[str] = []
        advisory_warnings: List[str] = []
        if wb_row.get("stop_level_crossed_before_reach") is True:
            advisory_warnings.append("STOP_LEVEL_CROSSED_BEFORE_REACH")

        is_reached_or_met = wb_outcome in ("PRICE_REACHED", "ALREADY_MET")
        # The one cap decision: the summary and the dashboard read it from `drift` instead of repeating it.
        drift["cap_applies"] = _cap_applies(drift["cap_price"], low_adj, wb_outcome)
        cap_exceeded = bool(drift["cap_applies"] and drift["cap_breached"])
        # Only an "already met" call relies on this check: the other outcomes already account for missing history.
        if split_err == "NO_PRICE_HISTORY" and wb_outcome != "ALREADY_MET":
            split_err = None
        live_stop_breach = bool(adj_levels["stop"] is not None and spot is not None and spot <= adj_levels["stop"])
        # Owner decision: pre-reach breakout stop crossings stay advisory, never permanent INVALIDATED.
        live_stop_invalidates = live_stop_breach and (is_reached_or_met or trigger_op != ">=")
        if live_stop_breach and not live_stop_invalidates:
            advisory_warnings.append("STOP_LEVEL_CROSSED_BEFORE_REACH")

        # Only apply live-spot-based staleness checks (ENH_119 / target exceeded / friction hurdle)
        # once the setup is reached/met or spot is inside the entry range (never prematurely on unreached limits).
        check_live_entry_quality = is_reached_or_met or spot_in_range

        if wb_outcome in _UNCHECKABLE_WB_OUTCOMES or split_err is not None or quote_mode == "UNAVAILABLE":
            state = "DATA_INSUFFICIENT_OR_STALE"
            if wb_outcome in _UNCHECKABLE_WB_OUTCOMES:
                reason_codes.append(wb_outcome)
                if wb_row.get("reason"):
                    reason_codes.append(str(wb_row["reason"]))
            if split_err:
                reason_codes.append(split_err)
            reason_codes.extend(quote_reasons)
        elif (
            wb_outcome in _STOP_INVALIDATION_OUTCOMES
            or stop_after == "YES"
            or live_stop_invalidates
            or superseded_neg
        ):
            state = "INVALIDATED"
            if wb_outcome in _STOP_INVALIDATION_OUTCOMES:
                reason_codes.append(wb_outcome)
            if stop_after == "YES":
                reason_codes.append("STOP_TOUCHED_AFTER_REACH")
            if live_stop_invalidates:
                reason_codes.append("STOP_BREACHED_LIVE")
            if superseded_neg:
                reason_codes.append("SUPERSEDED_BY_DEFENSIVE_CALL")
        elif (
            (wb_outcome == "STILL_WATCHING" and spot_in_range and (
                (needs_close and quote_mode == "LIVE_RTH")
                or quote_mode == "EXTENDED_HOURS"
                or quote_mode == "MARKET_CLOSED_REFERENCE"
            ))
            or (wb_outcome == "PRICE_REACHED" and stop_after == "UNCLEAR")
        ):
            state = "TRIGGER_REACHED_UNCONFIRMED"
            if wb_outcome == "PRICE_REACHED" and stop_after == "UNCLEAR":
                reason_codes.append("SAME_DAY_STOP_ORDER_UNCLEAR")
            elif quote_mode == "EXTENDED_HOURS":
                reason_codes.append("OFF_HOURS_PRINT_NORDEA_BLACKOUT")
            elif quote_mode == "MARKET_CLOSED_REFERENCE":
                reason_codes.append("MARKET_CLOSED_REFERENCE")
            elif needs_close:
                reason_codes.append("NEEDS_CLOSE_OPEN_SESSION")
        elif (
            wb_outcome == "NOT_REACHED"
            or cap_exceeded
            or regime_diff["regime_changed"]
            or bool(votes.get("council_halted"))
            or superseded_buy
            or (check_live_entry_quality and (
                rr["enh_119_stop_exceeded"]
                or rr["rr_status"] == "TARGET_ALREADY_EXCEEDED"
                or (rr["clears_friction_hurdle"] is False)
            ))
        ):
            state = "POTENTIALLY_STALE"
            if wb_outcome == "NOT_REACHED":
                reason_codes.append("BEYOND_WATCH_WINDOW")
            if cap_exceeded:
                reason_codes.append("PRICE_CAP_EXCEEDED")
            if regime_diff["regime_changed"]:
                reason_codes.append("REGIME_CHANGED")
            if votes.get("council_halted"):
                reason_codes.append("COUNCIL_HALTED_AT_CALL")
            if superseded_buy:
                reason_codes.append("SUPERSEDED_BY_NEWER_CALL")
            if check_live_entry_quality and rr["enh_119_stop_exceeded"]:
                reason_codes.append("STOP_DISTANCE_EXCEEDS_ENH_119")
            if check_live_entry_quality and rr["rr_status"] == "TARGET_ALREADY_EXCEEDED":
                reason_codes.append("TARGET_ALREADY_EXCEEDED")
            if check_live_entry_quality and rr["clears_friction_hurdle"] is False:
                reason_codes.append("BELOW_FRICTION_HURDLE")
        elif wb_outcome in ("PRICE_REACHED", "ALREADY_MET") or (
            wb_outcome == "STILL_WATCHING" and not needs_close and quote_mode == "LIVE_RTH" and spot_in_range
        ):
            state = "TRIGGER_CONFIRMED"
            if wb_outcome in ("PRICE_REACHED", "ALREADY_MET"):
                reason_codes.append(wb_outcome)
            else:
                reason_codes.append("LIVE_RTH_TRIGGER_TOUCH")
            if quote_mode == "MARKET_CLOSED_REFERENCE":
                advisory_warnings.append("MARKET_CLOSED_REFERENCE")
            if wb_outcome == "PRICE_REACHED" and low_adj is not None and spot is not None and spot < low_adj:
                advisory_warnings.append("SLIPPED_BACK_BELOW_TRIGGER")
        else:
            state = "TRIGGER_NOT_REACHED"
            reason_codes.append("AWAITING_PRICE_CONDITION")
            if quote_mode == "MARKET_CLOSED_REFERENCE":
                advisory_warnings.append("MARKET_CLOSED_REFERENCE")

        # Layer 2: Orthogonal Gate Overlay (never alters Layer 1 structural state)
        active_gates: List[Dict[str, str]] = []
        blocking_flag = False
        capped_flag = False
        for v in blocking_global_vetoes:
            blocking_flag = True
            active_gates.append({
                "rule_id": str(v.get("rule_id") or "GLOBAL_VETO"),
                "severity": "BLOCK",
                "reason": str(v.get("reason") or "Global risk veto active"),
            })

        setup_info = _classify_watchlist_setup(live_row, permissibility) if isinstance(live_row, Mapping) else None
        setup_name = str(setup_info.get("setup") or "").upper() if setup_info else None
        if setup_name and setup_name in blocked_setups:
            blocking_flag = True
            active_gates.append({
                "rule_id": str(binding_rule or "A-3"),
                "severity": "BLOCK",
                "reason": f"{setup_name} setup blocked under current rates/credit regime",
            })
        if setup_info and setup_info.get("vwap_execution_blocked"):
            blocking_flag = True
            active_gates.append({
                "rule_id": "GATE_LIQ_01",
                "severity": "BLOCK",
                "reason": f"|distance from VWAP| exceeds {VWAP_EXECUTION_BLOCK:.1f}%",
            })
        if setup_info and setup_info.get("distance_from_vwap") is not None and setup_info["distance_from_vwap"] < 0:
            advisory_warnings.append("BELOW_VWAP_ENH_87")

        sec_status = _cached_sec_dilution(ticker, sec_cache, now_ts)
        if sec_status == "DILUTION_VETO":
            blocking_flag = True
            active_gates.append({
                "rule_id": "ENH_117",
                "severity": "BLOCK",
                "reason": "Cached SEC filing flags potential dilution within 72h",
            })

        if macro_tier1_active:
            capped_flag = True
            active_gates.append({
                "rule_id": "ENH_47",
                "severity": "CAP",
                "reason": f"Tier-1 macro release within {MACRO_CALENDAR_TIER1_HOURS}h (50% size cap)",
            })
        elif global_size_cap is not None and global_size_cap < _ONE:
            capped_flag = True
            active_gates.append({
                "rule_id": str(binding_rule or "SIZE_CAP"),
                "severity": "CAP",
                "reason": f"New buys capped at {int(round(float(global_size_cap) * 100))}% of normal size",
            })

        gate_status = "BLOCKED_BY_GATE" if blocking_flag else ("CAPPED" if capped_flag else "CLEAR")
        gate_overlay = {
            "status": gate_status,
            "active_gates": active_gates,
            "unchecked_gates": [g["rule_id"] for g in unchecked_gates],
            "size_cap": _q2(global_size_cap),
            "binding_rule": binding_rule,
            "setup_classification": setup_name,
            "sec_dilution_status": sec_status,
            "implied_spread_status": "UNAVAILABLE",
            "exemption_check_required": blocking_flag,
        }

        # Portfolio & trade-journal context (advisory only)
        sec_info = ticker_sectors.get(ticker) if isinstance(ticker_sectors.get(ticker), Mapping) else {}
        sec_name = sec_info.get("sector") or None
        merton = None
        if spy_closes is not None and df is not None:
            cand_closes = daily_closes(df, LOOKBACK_SESSIONS)
            if cand_closes is not None:
                merton = compute_merton_limit(cand_closes, spy_closes)
        entered_journal, entered_at = _match_journal_buys(ticker, decided_utc_dt, trades or ())
        if entered_journal:
            advisory_warnings.append("ALREADY_ENTERED_IN_JOURNAL")

        portfolio_ctx = {
            "held": ticker in held_weights,
            "weight_pct": held_weights.get(ticker),
            "sector": sec_name,
            "sector_weight_pct": sector_weights.get(str(sec_name)) if sec_name else None,
            "merton_display_limit_pct": merton.get("limit_pct") if isinstance(merton, Mapping) else None,
            "pending_proposal": ticker in pending_prop_tickers,
            "already_entered_in_journal": entered_journal,
            "entered_at_utc": entered_at,
        }

        age_days = (now_dt.date() - decided_date).days if decided_date is not None else None
        raw_out_levels = {k: (_q4(v) if v is not None else None) for k, v in raw_levels.items()}
        adj_out_levels = {k: (_q4(v) if v is not None else None) for k, v in adj_levels.items()}

        plain_summary = _build_plain_summary(
            ticker, state, quote_mode, spot, drift, rr, gate_overlay, adj_levels, portfolio_ctx, advisory_warnings,
            levels_comparable=split_factor is not None,
        )

        candidates.append({
            "plan_key": plan_key,
            "decision_id": raw_entry.get("id") if raw_entry is not None else wb_row.get("id"),
            "session_id": raw_entry.get("session_id") if raw_entry is not None else None,
            "decided_date": wb_row.get("decided_date"),
            "decided_at_utc": decided_utc_iso,
            "age_calendar_days": age_days,
            "ticker": ticker,
            "action": action,
            "price_condition": wb_row.get("price_condition"),
            "trigger_op": trigger_op,
            "needs_close": needs_close,
            "raw_levels": raw_out_levels,
            "split_factor": _q4(split_factor) if split_factor is not None else None,
            "adjusted_levels": adj_out_levels,
            "waiting_buy_outcome": wb_outcome,
            "resolved_date": wb_row.get("resolved_date"),
            "sessions_to_reach": wb_row.get("sessions_to_reach"),
            "reached_at": wb_row.get("reached_at"),
            "reached_price_adj": reached_adj,
            "stop_after_reach": stop_after,
            "stop_level_crossed_before_reach": bool(wb_row.get("stop_level_crossed_before_reach")),
            "quote_mode": quote_mode,
            "live_quote": quote_obj,
            "planner_state": state,
            "reason_codes": reason_codes,
            # Reported whatever the state: reason_codes drop these once a stronger state applies.
            "superseded_by": "DEFENSIVE_CALL" if superseded_neg else ("NEWER_BUY" if superseded_buy else None),
            "council_halted_at_call": bool(votes.get("council_halted")),
            "recorded_call": _recorded_call(raw_entry, wb_row, votes),
            "advisory_warnings": advisory_warnings,
            "gate_overlay": gate_overlay,
            "drift": drift,
            "risk_reward": rr,
            "regime_diff": regime_diff,
            "portfolio_context": portfolio_ctx,
            "plain_summary": plain_summary,
        })

    by_state = {st: sum(1 for c in candidates if c["planner_state"] == st) for st in PLANNER_STATES}
    summary = {
        "total_candidates": len(candidates),
        "by_state": by_state,
        "blocked_by_gate_count": sum(1 for c in candidates if c["gate_overlay"]["status"] == "BLOCKED_BY_GATE"),
        "capped_count": sum(1 for c in candidates if c["gate_overlay"]["status"] == "CAPPED"),
        "already_entered_count": sum(1 for c in candidates if c["portfolio_context"]["already_entered_in_journal"]),
        "held_beside_another_call": int((wb.get("summary") or {}).get("held_beside_another_call") or 0),
        "repeats_left_out": int((wb.get("summary") or {}).get("repeats_left_out") or 0),
    }

    visible = candidates if include_closed_outcomes else [
        c for c in candidates if c["planner_state"] not in ("INVALIDATED",) and c["waiting_buy_outcome"] != "NOT_REACHED"
    ]
    # Within each priority bucket, newest decided_date first
    visible.sort(key=lambda c: str(c.get("decided_date") or ""), reverse=True)
    visible.sort(key=lambda c: _STATE_PRIORITY.get(c["planner_state"], 99))

    eff_limit = max(1, min(_MAX_LIMIT, int(limit) if limit is not None else _DEFAULT_LIMIT))
    overall_quote_mode = (
        "LIVE_RTH" if market_status == "OPEN"
        else ("EXTENDED_HOURS" if market_status in ("PRE-MARKET", "AFTER-HOURS")
              else ("MARKET_CLOSED_REFERENCE" if market_status == "CLOSED" else "UNAVAILABLE"))
    )

    return {
        "status": "ready",
        "basis": "advisory_live_opportunity_review_not_execution_or_hit_rate",
        "as_of_utc": as_of_utc or now_dt.isoformat().replace("+00:00", "Z"),
        "market_status": market_status,
        "quote_mode": overall_quote_mode,
        "watch_sessions": WATCH_SESSIONS,
        "context": {
            "regime": live_regime,
            "vix": _q2(live_vix),
            "unchecked_gates": unchecked_gates,
            "spy_gamma_reading": spy_gamma,
            "global_vetoes": [
                {"rule_id": v.get("rule_id"), "action": v.get("action"), "reason": v.get("reason")}
                for v in global_vetoes
            ],
            "blocking_veto_count": len(blocking_global_vetoes),
            "new_buy_limits": {
                "size_cap": _q2(global_size_cap),
                "binding_rule": binding_rule,
                "blocked_setups": sorted(blocked_setups),
            },
            "macro_shield_active": bool(macro_cal.get("shield_active")) if "shield_active" in macro_cal else None,
            "macro_next_event": next_ev.get("name") or next_ev.get("title"),
            "macro_hours_away": _q2(hours_away),
            "unallocated_cash_eur": _q2(cash_eur),
            "unallocated_cash_usd": _q2(cash_usd),
            "eurusd_rate": _q4(fx_dec),
            "nordea_level": nordea_level,
            "nordea_round_trip_pct": default_us_rt_pct,
            "benchmark_history_status": benchmark_status,
        },
        "summary": summary,
        "candidates": visible[:eff_limit],
    }
