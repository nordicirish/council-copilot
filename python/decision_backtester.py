"""Deterministic Decision Log Backtester (Phase 2).

Evaluates historical decision_log entries against cached/provided OHLCV daily
bars to quantify:
  1. Gross forward price moves from the logged/entry price (`ret_1d_pct`,
     `ret_3d_pct`, `ret_5d_pct`, `max_favorable_pct`, `max_adverse_pct`).
  2. Estimated net directional payoff (`net_directional_ret_5d_pct`,
     `net_profitable`) after Nordea percentage execution friction from
     `broker_fees.round_trip_costs()` (full round-trip for BUY/ADD/EXECUTE/
     ACCUMULATE, one-way half round-trip for TRIM/SELL/EXIT/REDUCE/LIQUIDATE,
     0% for HOLD/REJECT/AVOID; excludes EUR minimum fee floor when tranche
     notional is not logged).
  3. Relative benchmark performance vs SPY (`vs_spy_5d_pct`, `hit`):
     - When both stock and SPY entry spots are logged (`logged_spot_pair`),
       both are measured from the contemporaneous decision-time spot to the
       exact +5 session close.
     - Otherwise (`close_to_close_exact_dates`), both are measured close-to-
       close across identical start and end trading dates so intraday entry
       prices never skew benchmark alpha.

Every change of call is scored at its own time and price: SELL, BUY, SELL in one day is three calls
(`dedupe_decision_entries`). `call_timing` scores each from its price until the Council changed the call,
or the close. `stock_day_summary` gives each stock the same weight per day however often its call changed.

A decision is scored only once five full sessions have closed after its anchor
session and both the stock and SPY have final bars on the required exact dates.
"""

from __future__ import annotations

from bisect import bisect_left
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
import re
import threading
import time
from typing import AbstractSet, Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

BENCHMARK_TICKER = "SPY"
HOLDING_SESSIONS = 5
MAX_SPOT_PAIR_SKEW_SECONDS = 300  # Max observation-time skew (5 min) for contemporaneous stock/SPY spot pairing
_VALID_PRICE_VALIDITY = "VALID"
_ACTIONABLE_FRESHNESS = frozenset({"CURRENT", "DELAYED"})
_NY_TZ = ZoneInfo("America/New_York")
_MIN_UTC_DT = datetime(1, 1, 1, tzinfo=timezone.utc)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EVALUATION_METHODOLOGY: Dict[str, Any] = {
    "scoring_metric": "relative_vs_spy_close_to_close_5d",
    "benchmark_ticker": BENCHMARK_TICKER,
    "holding_sessions": HOLDING_SESSIONS,
    "benchmark_alignment": "logged_spot_pair_when_provenance_verified_else_close_to_close_exact_dates",
    "spot_pair_provenance_policy": "both_valid_and_current_or_delayed_with_aware_observation_times",
    "max_spot_pair_skew_seconds": MAX_SPOT_PAIR_SKEW_SECONDS,
    "realized_return_basis": "hypothetical_entry_to_5d_close_gross_with_nordea_pct_friction_net_estimate",
    "return_basis_disclaimer": "hypothetical_5d_forward_returns_not_realized_portfolio_pnl_or_broker_execution",
    "price_adjustment_policy": "adjusted_total_return_with_logged_spot_normalization_and_mismatch_guard",
    "directional_excursion_policy": "defensive_actions_invert_mfe_mae_so_upside_is_adverse",
    "recommendation_scoring_scope": "non_alert_council_calls_except_watch_unresolved_do_not_buy_and_buys_not_immediate_regardless_of_sa",
    "limit_buy_scoring_scope": "only_when_quote_was_inside_limit_at_decision_time_later_fills_not_tested",
    "same_day_change_scope": "every_change_of_call_with_a_saved_price_else_first_of_each_action_per_day",
    "agreement_score_interpretation": "consensus_strength_not_probability_of_success",
    "uncertainty_methodology": "cluster_weighted_hoeffding_95_conditional_on_disjoint_cluster_independence",
    "uncertainty_limitation": "non_overlapping_windows_do_not_prove_independence_macro_autocorrelation_may_persist",
}
MARKET_EVIDENCE_SCHEMA_VERSION = "1.0"
# New York date from which Council recommendations save a market snapshot (first stored 2026-12-28).
# Earlier rows can never have one.
MARKET_EVIDENCE_CAPTURE_START = date(2026, 12, 25)
MAX_MARKET_EVIDENCE_BYTES = 4096
SNAPSHOT_FINGERPRINT_SCOPE = "market_status_plus_0.5pct_bucketed_ticker_prices_and_ssot_digest"
_FORBIDDEN_EVIDENCE_KEYS = frozenset({
    "portfolio",
    "portfolio_snapshot",
    "ssot",
    "unallocated_cash_eur",
    "cash",
    "cash_balance",
    "shares",
    "wac",
    "avg_cost",
    "holdings",
    "positions",
    "equity_eur",
    "net_worth",
    "buying_power",
    "account",
    "orders",
    "execution_payload",
    "data_packet",
    "trade_lessons",
    "exchange_rate",
    "api_key",
    "token",
    "secret",
    "password",
})
_PRICE_BASIS_MISMATCH_UPPER_RATIO = 1.45
_PRICE_BASIS_MISMATCH_LOWER_RATIO = 0.68
_HOEFFDING_ALPHA_95 = 0.05
POSITIVE_ACTIONS = {"BUY", "ADD", "EXECUTE", "HOLD", "ACCUMULATE"}
DEFENSIVE_ACTIONS = {"TRIM", "SELL", "EXIT", "REDUCE", "LIQUIDATE", "REJECT", "AVOID"}
_OPENING_ORDER_ACTIONS = {"BUY", "ADD", "EXECUTE", "ACCUMULATE"}
_CLOSING_ORDER_ACTIONS = {"TRIM", "SELL", "EXIT", "REDUCE", "LIQUIDATE"}
_NON_TICKER_LABELS = {"SESSION", "PORTFOLIO", "SYSTEM", "MARKET", "COUNCIL", "GLOBAL"}
# The sets above are scoring directions (HOLD is measured with the long side). These say what was asked for.
BUY_SIDE_ACTIONS = frozenset({"BUY", "ADD", "ACCUMULATE"})
SELL_SIDE_ACTIONS = frozenset(_CLOSING_ORDER_ACTIONS)


def recommendation_class(action: Any) -> str:
    """BUY_SIDE, SELL_SIDE, NEUTRAL (HOLD), INFORMATIONAL (WATCH/AVOID), VERDICT (EXECUTE/REJECT) or UNCLASSIFIED."""
    act = str(action or "").strip().upper()
    if act in BUY_SIDE_ACTIONS:
        return "BUY_SIDE"
    if act in SELL_SIDE_ACTIONS:
        return "SELL_SIDE"
    if act == "HOLD":
        return "NEUTRAL"
    if act in ("WATCH", "AVOID"):
        return "INFORMATIONAL"
    if act in ("EXECUTE", "REJECT"):
        return "VERDICT"
    return "UNCLASSIFIED"


_NEGATED_BUY_PATTERN = (
    r"(?:DO\s+NOT|DON['\u2019]?T|NEVER)\s+(?:BUY|ADD|ACCUMULATE)|NOT\s+A\s+BUY|AVOID\s+(?:BUYING|ADDING)"
)
_NEGATED_BUY_RE = re.compile(rf"\b(?:{_NEGATED_BUY_PATTERN})\b", re.IGNORECASE)

try:
    from broker_fees import (
        CURRENCY_FEE as _BROKER_CURRENCY_FEE,
        DEFAULT_US_FRICTION_HURDLE_PCT,
        NORDEA_US_FEES as _NORDEA_US_FEES,
        ROUND_TRIP_SPREAD as _BROKER_ROUND_TRIP_SPREAD,
        round_trip_costs as _broker_round_trip_costs,
    )
except ImportError:
    try:
        from python.broker_fees import (
            CURRENCY_FEE as _BROKER_CURRENCY_FEE,
            DEFAULT_US_FRICTION_HURDLE_PCT,
            NORDEA_US_FEES as _NORDEA_US_FEES,
            ROUND_TRIP_SPREAD as _BROKER_ROUND_TRIP_SPREAD,
            round_trip_costs as _broker_round_trip_costs,
        )
    except ImportError:
        DEFAULT_US_FRICTION_HURDLE_PCT = 0.85
        _BROKER_CURRENCY_FEE = Decimal("0.003")
        _BROKER_ROUND_TRIP_SPREAD = Decimal("0.0013")
        _NORDEA_US_FEES = {}
        _broker_round_trip_costs = None

try:
    from yahoo_throttle import YAHOO_THROTTLE, is_rate_limit_error
except ImportError:
    try:
        from python.yahoo_throttle import YAHOO_THROTTLE, is_rate_limit_error
    except ImportError:
        YAHOO_THROTTLE = None
        def is_rate_limit_error(_exc: Any) -> bool:
            return False

try:
    from market_timing import session_close_et
except ImportError:  # pragma: no cover - package-mode import
    from python.market_timing import session_close_et

try:
    from sector_rotation import ROTATION_SIGNAL_BUCKETS
except ImportError:
    try:
        from python.sector_rotation import ROTATION_SIGNAL_BUCKETS
    except ImportError:
        ROTATION_SIGNAL_BUCKETS = ("held_outflow", "early_inflow", "defensive_shift")

_HIST_CACHE_LOCK = threading.RLock()
_BACKTEST_HIST_CACHE: Dict[str, tuple[float, Any]] = {}
_BACKTEST_HIST_TTL_SEC = 21600  # 6 hours
_BACKTEST_NEG_TTL_SEC = 300  # 5 minutes for failed/empty lookups


def _safe_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _lookup_cached_history(ticker: str) -> Any:
    sym = str(ticker or "").strip().upper()
    if not sym or sym in _NON_TICKER_LABELS:
        return None
    try:
        from fetch_stocks import cache
        cached_df = cache.history.get(sym)
        if cached_df is not None and not getattr(cached_df, "empty", True):
            return cached_df
    except Exception:
        try:
            from python.fetch_stocks import cache
            cached_df = cache.history.get(sym)
            if cached_df is not None and not getattr(cached_df, "empty", True):
                return cached_df
        except Exception:
            pass
    return None


def _default_history_provider(ticker: str) -> Any:
    sym = str(ticker or "").strip().upper()
    if not sym or sym in _NON_TICKER_LABELS:
        return None
    cached_df = _lookup_cached_history(sym)
    if cached_df is not None:
        return cached_df

    now = time.time()
    with _HIST_CACHE_LOCK:
        hit = _BACKTEST_HIST_CACHE.get(sym)
        if hit:
            ttl = _BACKTEST_HIST_TTL_SEC if hit[1] is not None else _BACKTEST_NEG_TTL_SEC
            if (now - hit[0]) < ttl:
                return hit[1]

    if YAHOO_THROTTLE is not None and YAHOO_THROTTLE.cooling_down():
        return None

    try:
        import yfinance as yf
        df = yf.Ticker(sym).history(period="6mo", auto_adjust=True)
        if df is not None and not getattr(df, "empty", True):
            with _HIST_CACHE_LOCK:
                _BACKTEST_HIST_CACHE[sym] = (now, df)
            return df
        with _HIST_CACHE_LOCK:
            _BACKTEST_HIST_CACHE[sym] = (now, None)
    except Exception as exc:
        if YAHOO_THROTTLE is not None and is_rate_limit_error(exc):
            YAHOO_THROTTLE.record_rate_limited(f"backtester:{sym}")
        with _HIST_CACHE_LOCK:
            _BACKTEST_HIST_CACHE[sym] = (now, None)
        return None
    return None


def _extract_ticker_from_entry(entry: Dict[str, Any]) -> str:
    raw = entry.get("ticker")
    if isinstance(raw, str) and raw.strip():
        sym = raw.strip().upper()
        return "" if sym in _NON_TICKER_LABELS else sym
    # Fallback for terse legacy rows only (e.g. action_proposed "TRIM RCAT"). A long value is a whole
    # transcript pasted into the field, where the first caps word is prose ("HOLD", "VIX"), not a ticker.
    text = f"{entry.get('action_proposed') or ''} {entry.get('lesson') or ''}".strip()
    if len(text) > 80:
        return ""
    for m in re.finditer(r"\b([A-Z]{2,5})\b", text):
        cand = m.group(1).upper()
        if cand not in _NON_TICKER_LABELS and cand not in POSITIVE_ACTIONS and cand not in DEFENSIVE_ACTIONS:
            return cand
    return ""


def _extract_action_from_entry(entry: Dict[str, Any]) -> str:
    """Action token in a stored row. A negated buy is AVOID, and EXECUTE counts only when no real action is named."""
    for key in ("action", "trade_state", "verdict", "action_proposed", "decision", "outcome"):
        val = str(entry.get(key) or "").strip().upper()
        if not val:
            continue
        scan = _NEGATED_BUY_RE.sub(" ", val)
        for tok in sorted(POSITIVE_ACTIONS | DEFENSIVE_ACTIONS, key=lambda t: (t == "EXECUTE", -len(t), t)):
            if re.search(rf"\b{re.escape(tok)}\b", scan):
                return tok
        if scan != val:
            return "AVOID"
    return "HOLD"


def _flatten_decision_entries(decision_log: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    flattened: List[Dict[str, Any]] = []
    for item in decision_log:
        if not isinstance(item, dict):
            continue
        nested = item.get("decisions")
        if isinstance(nested, list) and nested:
            parent_date = item.get("date") or item.get("timestamp") or item.get("timestamp_utc")
            for sub in nested:
                if not isinstance(sub, dict):
                    continue
                merged = dict(sub)
                if parent_date and not (merged.get("date") or merged.get("timestamp") or merged.get("timestamp_utc")):
                    merged["timestamp"] = parent_date
                flattened.append(merged)
            continue
        if str(item.get("ticker") or "").strip().upper() in _NON_TICKER_LABELS:
            continue
        flattened.append(item)
    return flattened


_LOGGABLE_RECO_ACTIONS = {"BUY", "ADD", "ACCUMULATE", "TRIM", "SELL", "EXIT", "REDUCE", "HOLD", "AVOID"}
_RECO_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s.*actionable recommendations?", re.IGNORECASE)
_SECTION_END_RE = re.compile(r"^\s{0,3}(?:#{1,6}\s|---+\s*$|<details)")
_BULLET = r"^\s*(?:[*\-+]|\d+[.)])\s+"
_TICKER = r"(?P<ticker>\^?[A-Z][A-Z0-9.\-]{0,9})\b"
_RECO_BULLET_RE = re.compile(rf"{_BULLET}\[?(?P<action>[A-Z_]+)\]?\s+{_TICKER}(?P<rest>.*)$")
_PRICE_RE = re.compile(r"\$\s?([0-9]{1,6}(?:,[0-9]{3})*(?:\.[0-9]{1,4})?)")

# Action phrases of more than one word, and the prescribed words that are not scorable per-ticker calls.
_WAITING_BUY_PATTERN = (
    r"(?:BUY|ADD|ACCUMULATE)\s+(?:ON\s+(?:A\s+)?(?:TRIGGER|PULLBACK|DIP|BREAKOUT|RECLAIM|RETEST|CONFIRMATION)"
    r"|ONLY\s+IF|IF\s+TRIGGERED)"
)
_WATCH_PATTERN = r"WATCH\s+FOR\s+(?:A\s+)?BUY\s+SETUP|WAIT\s+FOR\s+(?:A\s+)?CONFIRMATION|WATCH|WAIT"
_PHRASE = rf"{_NEGATED_BUY_PATTERN}|{_WAITING_BUY_PATTERN}|{_WATCH_PATTERN}|EXECUTE|BUY\s+NOW"
_PHRASE_BULLET_RE = re.compile(
    rf"{_BULLET}(?:\[\s*(?P<bracket>{_PHRASE})\s*\]|(?P<bare>{_PHRASE}))(?:\s*:)?\s+\$?{_TICKER}(?P<rest>.*)$"
)
_WAITING_BUY_RE = re.compile(_WAITING_BUY_PATTERN)
_WATCH_RE = re.compile(_WATCH_PATTERN)
# A bracketed bullet that names an action in a form not understood above: kept as UNRESOLVED, never guessed.
_UNREAD_BULLET_RE = re.compile(rf"{_BULLET}\[(?P<bracket>[^\]\[]{{2,60}})\]\s*(?::\s*)?\$?{_TICKER}(?P<rest>.*)$")
_ACTION_WORD_RE = re.compile(
    r"\b(?:BUY|ADD|ACCUMULATE|TRIM|SELL|EXIT|REDUCE|LIQUIDATE|HOLD|AVOID|WATCH|EXECUTE|REJECT)\b", re.IGNORECASE
)
_MORE_TICKERS_RE = re.compile(r"\s*(?:,|/|&|\+|and\b)\s*\$?(\^?[A-Z][A-Z0-9.\-]{0,9})\b")
# "WAIT FOR EARNINGS NVDA": without brackets the word after the phrase may not be the ticker.
_FILLER_WORDS = frozenset({"A", "ANY", "AT", "FOR", "IF", "INTO", "MORE", "NEW", "ON", "THE", "TO", "UNTIL"})
_CAPS_RUN_RE = re.compile(r"(?:\s+\^?[A-Z][A-Z0-9.\-]{0,9}\b)+")
MAX_UNSCORED_PER_REPLY = 10
MAX_RECO_TEXT = 500

# "do not add above $145" caps a real buy; "do not buy" on its own cancels it.
_BODY_NEGATED_BUY_RE = re.compile(
    rf"\b(?:{_NEGATED_BUY_PATTERN}|(?:DO\s+NOT|DON['\u2019]?T|NEVER)\s+(?:EXECUTE|ENTER|OPEN|INITIATE|PURCHASE)"
    r"|NO\s+(?:NEW\s+)?(?:BUY|BUYS|BUYING|ADDS?|ENTRY|ENTRIES)|NO\s+NEW\s+POSITIONS?)\b"
    r"(?![^;,()\n$]{0,40}\b(?:above|over|beyond|past|more|below|under|at|unless|if|until|before|after|into|los(?:ers?|ing))\b)"
    r"|\bnot\s+recommended\b|\bhold\s+off\b(?!\s+(?:until|unless|before)\b)|\bstand\s+aside\b|\bskip\b"
    r"|\b(?:setup|entry|trade|trigger|order|signal)\s+(?:has\s+|is\s+)?expired\b|^[\s:\-\u2013\u2014]*expired\b"
    r"|\bno\s+longer\s+(?:valid|actionable|recommended|a\s+buy)\b|(?<!not\s)(?<!no\s)\b(?:vetoed|blocked)\b"
    r"|(?<![\d.,])0\s*(?:sh|shares?)\b",
    re.IGNORECASE,
)
_LEVEL_RE = re.compile(
    r"\$\s?([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,4})?|[0-9]{1,6}(?:\.[0-9]{1,4})?)(?![0-9]|\.[0-9]|\s?[KMBkmb]\b)"
)
_CLAUSE_CUT_RE = re.compile(r"[;()\u2014\u2013]|\.\s|,(?!\d{3})")
_CAP_RE = re.compile(
    r"\b(?:do\s+not|don['\u2019]?t|never|avoid|no)\s+(?:new\s+)?(?:chas\w+|buy\w*|add\w*|pay\w*|enter\w*|entry|entries)\b"
    r"|\bno\s+higher\s+than\b|\bnot\s+(?:above|over)\b",
    re.IGNORECASE,
)
_NOT_BELOW_RE = re.compile(r"\bnot\s+(?:below|under)\b", re.IGNORECASE)
_BUY_STOP_RE = re.compile(r"\bbuy[- ]stop\b", re.IGNORECASE)
_STOP_RE = re.compile(
    r"(?<!buy[- ])\bstop(?:[- ]loss)?\b|\bSL\b|\binvalidat\w*|\bloses?\b|\bbreach\w*|\bbreakdown\b|\b(?:breaks?|closes?)\s+(?:below|under)\b",
    re.IGNORECASE,
)
_TARGET_RE = re.compile(r"\btargets?\b|\bPT\b|\bTP\b|\bT[123]\b|\btake[- ]profit\b", re.IGNORECASE)
_LIMIT_RE = re.compile(r"\blimit\b", re.IGNORECASE)
_UP_RE = re.compile(r">=|\u2265|>|\b(?:above|over|breakout|breaks?|reclaims?|clears?|crosses|rall(?:y|ies))\b", re.IGNORECASE)
_DOWN_RE = re.compile(
    r"<=|\u2264|<|\b(?:below|under|dips?|pull\s?backs?|retests?|drops?|falls?|slips?|support)\b", re.IGNORECASE
)
_AT_RE = re.compile(r"\b(?:at|near|around|entry|enter|between|zone|range)\b|@|~", re.IGNORECASE)
_SUFFIX_ROLE_RE = re.compile(
    r"^\s{0,3}(stop|target|limit|pull\s?back|dip|retest|support|breakout|breaks|reclaim)\b(?![^$;,()]{0,20}\$)", re.IGNORECASE
)
_UNTIL_RE = re.compile(r"\b(?:until|unless|before)\b", re.IGNORECASE)
# Figures that describe the market ("spot $150", "3% above VWAP $118", "VWAP support at $115", "50-day at $115"), not a
# price to act on. "near support", "pullback to support" and "if support" name a level to act on, so those words end it.
_DESCRIBED_LEVEL_RE = re.compile(
    r"^\W*(?:(?:key|major|next|nearest|strong)\s+)*hold(?:s|ing)\s+above\b"
    r"|(?:^|\b(?:with|has|have|given)\b(?!-))[^\w$]*"
    r"(?:(?!(?:at|near|around|to|towards?|into|on|onto|from|off|if|when|once|until|unless|after|above|below|over|under"
    r"|buy|add|accumulate|enter|entry|limit|bid|order|dips?|pull\w*|retests?|reclaims?|breaks?|breakout|clears?"
    r"|stop|target|sell|trim|exit|profit)\b)\w[\w-]*\s+){0,4}"
    r"(?:(?:support|resistance)\b"
    r"|(?:vwap|sma|ema|(?:\d+-)?day|average|wall|flip|poc)\b(?:\s+(?:is|sits|at|near|around|level|line)\b){0,3}[^\w$]{0,5}$)",
    re.IGNORECASE,
)
_QUOTE_RE = re.compile(r"\b(?:spot|current(?:ly)?|trading|last)\b|\d\s?%\s+(?:above|below|over|under)\b", re.IGNORECASE)
_TRADE_VALUE_SUFFIX_RE = re.compile(r"^\s*(?:total|notional|worth|position|of\s+(?:stock|shares))\b", re.IGNORECASE)
# "$118-$121", "$118 to $121", "$118-121". Without its own $ sign a far figure must be attached: "$130 - 3 tranches".
_RANGE_RE = re.compile(
    r"(?:\s*(?P<sep>-|\u2013|to\b|and\b)\s*\$\s?|[-\u2013](?=[0-9]))(?P<high>[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]{1,4})?|[0-9]{1,6}(?:\.[0-9]{1,4})?)"
    r"(?![0-9%]|\.[0-9]|\s?(?:%|sh|shares|days?|sessions?|[KMBkmb]\b))"
)
_IF_RE = re.compile(r"\b(?:if|when|once)\b", re.IGNORECASE)
_CONDITION_RE = re.compile(
    r"\b(?:if|when|once|pending|provided|contingent|awaiting|wait(?:ing)?\s+for|only\s+(?:on|after|above|below)"
    r"|(?:no|not|n['\u2019]t|never|hold\s+off)\b[^;,.$]{0,30}\b(?:until|unless|before)"
    r"|(?:after|upon)\s+(?:a\s+)?(?:confirm\w*|close|reclaim|breakout|retest)"
    r"|on\s+(?:a\s+)?(?:trigger|pull\s?back|dip|breakout|reclaim|retest|close|confirmation))\b",
    re.IGNORECASE,
)
# "Sell 5 sh limit $12 — why": the order, then the reason. A price range has no spaces around its dash.
_ORDER_REASON_CUT_RE = re.compile(r"\s[-–—]+\s")
# Wording about shares that are left, or an order that did not fill. It does not delay the order itself.
_LATER_SELL_RE = re.compile(
    r"(?:\b(?:and|then)\s+|[(;,]\s*)"
    r"(?:escalate\s+to|(?:exit|sell|trim|cut|stop)\s+(?:the\s+|any\s+)?(?:remainder|remaining|rest|balance)|fuller\s+(?:cut|exit))\b"
    r"(?:(?!\.\s|\s-+\s)[^;,()–—]|,(?=\d{3}))*"
    r"|\bif\s+(?:still\s+)?(?:unfilled|not\s+filled)\b",
    re.IGNORECASE,
)
# Any sign that the sell waits. Wide on purpose: a doubtful sell stays conditional.
_SELL_WAITS_RE = re.compile(
    rf"{_CONDITION_RE.pattern}|\b(?:unless|until|till|assuming|subject\s+to|whenever|as\s+soon\s+as|in\s+case|only|wait\w*|should"
    r"|trigger\w*|activat\w*|conditional\w*"
    r"|(?:on|upon|after|following)\s+(?:(?:an?|the|any|verified|confirmed|further|clean|decisive|hourly|daily)\s+)*"
    r"(?:break\w*|breach\w*|loss|los(?:es?|ing)|clos\w+|drops?|falls?|moves?|slips?|dips?|reject\w*|fail\w*|cross\w*|touch\w*))\b",
    re.IGNORECASE,
)
_EXIT_CLAUSE_RE = re.compile(rf"{_STOP_RE.pattern}|\b(?:sell|trim|exit|cut)\b", re.IGNORECASE)
# What makes a buy immediate. Anything else that is not empty is unclear, and an unclear buy is never scored.
_NOW_RE = re.compile(r"(?<!for )\b(?:now|immediately)\b|\bat\s+(?:the\s+)?market\b|\bmarket\s+order\b", re.IGNORECASE)
_SIZED_RE = re.compile(r"\d\s*(?:sh|shares?|%)|\b(?:position|size|tranche)\b", re.IGNORECASE)
# "Now" counts in a clause of plain order words. A size alone counts only when every clause is plain order words:
# "consider 5 sh" and "5 sh; cash floor blocks this" are unclear.
_ORDER_WORDS = frozenset(
    "a accumulate add additional all an another at buy buying capital enter equity execute first for full half immediately "
    "in initial initiate initiating market more nav new now of opening order portfolio position price right sh share "
    "shares size small start starter starting take target targets the to today total tranche up with worth notional".split()
)
# Wording that makes a buy wait. _NEEDS_RE and _TECHNICAL_RE also describe the market, so "now" overrides them.
_WAIT_RE = re.compile(
    r"\b(?:if|when|once|until|unless|after|upon|following|pending|provided|contingent|await\w*|wait\w*|defer\w*|postpone\w*"
    r"|yet|tomorrow|later|queued|suspended|paused|frozen|on\s+hold|cancell?ed|do\s+not\s+deploy|blocks?\s+(?:this|the|new|any)"
    r"|(?:at|on)\s+the\s+open|(?:mon|tues|wednes|thurs|fri)day|subject\s+to|(?:not|only)\s+(?:before|on|above|below|met|triggered|confirmed)"
    r"|next\s+(?:day|week|month|session|earnings)"
    r"|on\s+(?:a\s+)?(?:trigger|pull\s?back|dip|breakout|reclaim|retest|close|confirmation))\b",
    re.IGNORECASE,
)
_NEEDS_RE = re.compile(r"\b(?:confirm(?:s|ation)?|needs?|needed|requires?|required|must)\b", re.IGNORECASE)
_TECHNICAL_RE = re.compile(
    r"\b(?:above|over|below|under|reclaims?|breaks?|breakout|clears?|crosses|dips?|pull\s?backs?|retests?)\b", re.IGNORECASE
)
_EXIT_LEAD_IN_RE = re.compile(
    r"(?:\b(?:with|a|an|the|if|when|once|on|it|price|hard|protective|initial|trailing|and|your|set|use|until|unless|after|upon)\b\s*)+$",
    re.IGNORECASE,
)
# "a stop below VWAP once CPI clears": the stop has its level already, so what follows is the buy's own condition.
# "Stop at $112 after the fill" and "stop at breakeven after T1" are about the stop, not the buy.
_WAIT_AFTER_STOP = (
    r"(?:once|after|following|pending|provided|only|subject\s+to)\b"
    r"(?!\s+(?:(?:the|we|it|is|order|are|has|been)\s+){0,3}(?:fill\w*|entry|entered|purchase\w*|bought|execut\w*|t[123]|targets?)\b)"
)
_STOP_THEN_WAIT_RE = re.compile(
    r"((?:(?<!buy[- ])\bstop(?:[- ]loss)?|\bSL|\bexit|\binvalidat\w*)\s+(?:below|under|at)"
    r"(?:\s+(?!(?:once|after|following|pending|provided|only|subject|breakeven|cost|if|when|until|unless)\b)[^\s;,()$]+){1,4})"
    rf"\s+(?={_WAIT_AFTER_STOP})",
    re.IGNORECASE,
)
# One clause saying that the buy cannot be made. That outranks "at market" and a limit that was met. The clause must
# be about money or a limit on this buy: "no cash drag" and "does not exceed the position cap" are not.
_CANNOT_BUY_RE = re.compile(
    r"\b(?:insufficient|inadequate|not\s+enough|no|lack\s+of|lacks|lacking|out\s+of)\s+"
    r"(?:(?:available|free|spare|remaining|settled)\s+)?(?:cash|funds|funding|capital|buying\s+power)"
    r"(?:\s+(?:available|left|remaining|to\s+\w+|for\s+(?:this|it|the)(?:\s+\w+)?))?\s*$"
    r"|\b(?:cannot|can\s+not|can['\u2019]t)\s+(?:be\s+(?:funded|afforded|bought|executed)|(?:afford|fund)\b)"
    r"|\bnot\s+(?:affordable|funded|permitted|allowed)(?:\s+(?:by|under|per)\b|\s*$)"
    r"|(?<!no )\bcash\s+floor\s+(?:is\s+)?(?:breached|hit|reached|prevents?|binding)\b"
    r"|^\W*(?:(?:this|it|would)\s+){0,2}(?:exceeds?|breach(?:es)?)\s+(?:the\s+)?(?:(?:position|exposure|concentration|sector|size|cash)\s+)?"
    r"(?:limit|cap|budget)\b",
    re.IGNORECASE,
)
# Conditions a single price cannot prove.
_MORE_THAN_PRICE_RE = re.compile(
    r"\b(?:clos(?:e|es|ing)|volume|rvol|confirm(?:s|ation)?|vwap|earnings|cpi|fomc|vix|rsi)\b", re.IGNORECASE
)


def _direction(action: str) -> str:
    return "DEFENSIVE" if action in DEFENSIVE_ACTIONS else "POSITIVE"


def _price_role(context: str, suffix: str, sell_side: bool) -> Tuple[Optional[str], Optional[str]]:
    """(role, comparator) of one $ figure, from the words beside it. (None, None) when nothing says what it is."""
    if _QUOTE_RE.search(context) or (
        not sell_side and _DESCRIBED_LEVEL_RE.search(context)
        and not _STOP_RE.search(context) and not _TARGET_RE.search(context)
    ):
        return "quote", None
    up, down = _UP_RE.search(context), _DOWN_RE.search(context)
    if not sell_side and _BUY_STOP_RE.search(context):
        return "trigger", ">="
    if not sell_side and not _STOP_RE.search(context) and re.search(r"\b(?:sell|trim|exit|cut)\b", context, re.IGNORECASE):
        return ("target", None) if re.search(r"\b(?:sell|trim)\b", context, re.IGNORECASE) else ("quote", None)
    if _NOT_BELOW_RE.search(context):
        return ("limit" if sell_side else "trigger"), ">="
    if not sell_side and _CAP_RE.search(context) and not _UNTIL_RE.search(context):
        return "max_price", "<="
    if not sell_side and _STOP_RE.search(context) and re.search(r"\bbreak-?even\b", context, re.IGNORECASE):
        # "stop moves to breakeven after T1 at $150": the figure says when the stop moves, not where it is.
        return ("target", None) if _TARGET_RE.search(context) else ("quote", None)
    if _STOP_RE.search(context):
        return ("trigger", "<=") if sell_side else ("stop", None)
    if _TARGET_RE.search(context):
        return ("limit", ">=") if sell_side else ("target", None)
    if _LIMIT_RE.search(context):
        return "limit", ">=" if sell_side else "<="
    if up or down:
        op = ">=" if up and (not down or up.end() > down.end()) else "<="
        if not sell_side and op == "<=" and re.search(r"<|\u2264", context) and not _IF_RE.search(context):
            return "limit", "<="  # "buy <= $140" is a price cap, "if <= $140" is a trigger
        return "trigger", op
    tail = _SUFFIX_ROLE_RE.match(suffix)
    if tail:
        return _price_role(tail.group(1), "", sell_side)
    if _UNTIL_RE.search(context):
        return "trigger", None
    if _AT_RE.search(context):
        return "limit", ">=" if sell_side else "<="
    return None, None


def _without_exit_terms(clause: str) -> str:
    """`clause` without its stop or exit wording: "once it reclaims the 50-day with a stop at $110" keeps the first part."""
    kept: List[str] = []
    pos = 0
    while True:
        m = _EXIT_CLAUSE_RE.search(clause, pos)
        if not m:
            return " ".join(kept + [clause[pos:]])
        head = clause[pos:m.start()]
        kept.append(head[:-80] + _EXIT_LEAD_IN_RE.sub("", head[-80:]))
        price = _LEVEL_RE.search(clause, m.end())
        if not price:
            return " ".join(kept)
        pos = price.end()


def _buy_condition(body: str, levels: Dict[str, str], unexplained: bool, now: bool) -> str:
    """price_condition of a buy. Only plainly immediate wording gives UNCONDITIONAL."""
    clauses = [_without_exit_terms(c) for c in _CLAUSE_CUT_RE.split(body)]
    text = " ; ".join(clauses)
    orders = [c for c in clauses if {w.lower() for w in re.findall(r"[^\W\d_]+", c)} <= _ORDER_WORDS]
    now = now or any(_NOW_RE.search(c) for c in orders)
    if "trigger" in levels or _WAIT_RE.search(text) or (not now and _NEEDS_RE.search(text)):
        return "CONDITIONAL"
    if any(_CANNOT_BUY_RE.search(c) for c in _CLAUSE_CUT_RE.split(body)):
        return "UNCLEAR"
    if "limit" in levels or "max_price" in levels:
        return "LIMIT"
    if unexplained:
        return "UNCLEAR"
    if now:
        return "UNCONDITIONAL"
    if _TECHNICAL_RE.search(text):
        return "CONDITIONAL"
    immediate = (len(orders) == len(clauses) and _SIZED_RE.search(text)) or not re.search(r"\w", text)
    return "UNCONDITIONAL" if immediate else "UNCLEAR"


def _same_scale(low: str, high: str) -> bool:
    """False when two figures are too far apart to be one price range ("$130-3 tranches")."""
    a, b = Decimal(low), Decimal(high.replace(",", ""))
    return a > 0 and b > 0 and max(a, b) <= 2 * min(a, b)


def _is_trade_value(before: str, context: str, suffix: str) -> bool:
    """True for an amount of money ("~$900 total", "(5% of position, $900)") rather than a price."""
    bare = not context.strip(" ~\u2248")
    return bool(_TRADE_VALUE_SUFFIX_RE.match(suffix)) or (
        bare and ("~" in context or "\u2248" in context or before.rfind("(") > before.rfind(")"))
    )


def _is_plain_limit_sell(action: str, body: str) -> bool:
    """Whether a sell's own order is only a price limit, and the other prices are its reason or a later step.

    "Sell 5 sh limit $52.40 — ahead of the $51.90 stop" is one; "... — only if it breaks $51.90" is not.
    """
    text = _LATER_SELL_RE.sub(" ", body)
    order = next((part for part in _ORDER_REASON_CUT_RE.split(text) if part.strip()), "")
    if len(order) >= len(body.strip()) or _SELL_WAITS_RE.search(text):
        return False
    levels, _, _ = _read_levels(action, order)
    return "limit" in levels and "trigger" not in levels


def _read_levels(action: str, body: str) -> Tuple[Dict[str, str], Optional[str], bool]:
    """(price levels by role, trigger comparator, whether a price was left unexplained) stated in `body`."""
    sell_side = action in SELL_SIDE_ACTIONS
    sell_now = sell_side and bool(_NOW_RE.search(body))
    levels: Dict[str, str] = {}
    trigger_op: Optional[str] = None
    unexplained = bool(re.search(r"\$\s?\d{7,}", body))
    prev_end = 0
    for m in _LEVEL_RE.finditer(body):
        if m.start() < prev_end:  # already read as the far end of a range
            continue
        before = body[prev_end:m.start()]
        context = _CLAUSE_CUT_RE.split(before)[-1]
        amount = m.group(1).replace(",", "")
        prev_end = m.end()
        suffix = body[m.end():m.end() + 24]
        if _is_trade_value(before, context, suffix):
            continue
        role, op = _price_role(context, suffix, sell_side)
        if sell_now and re.search(r"\bstop\b", context, re.IGNORECASE) and not _IF_RE.search(context):
            role, op = "stop", None  # "trim 25% now, stop $92 on the rest"
        span = _RANGE_RE.match(body, m.end()) if role in ("limit", "trigger", None) else None
        if span and (span.group("sep") != "and" or "between" in context.lower()) and _same_scale(amount, span.group("high")):
            # "$118-$121": a buy zone is open up to its top, a sell zone from its bottom.
            prev_end = span.end()
            far = span.group("high").replace(",", "")
            if role:
                amount = (max if op == "<=" or not sell_side else min)(amount, far, key=Decimal)
        unexplained = unexplained or role is None or Decimal(amount) <= 0
        if role == "trigger" and role in levels and op != trigger_op:
            trigger_op = None  # "if <= $118 or >= $130": one comparator cannot describe it
        if role in (None, "quote") or role in levels or Decimal(amount) <= 0:
            continue
        levels[role] = amount
        if role == "trigger":
            trigger_op = op
    return levels, trigger_op, unexplained


def _read_price_terms(action: str, body: str, waiting: bool = False, now: bool = False) -> Dict[str, Any]:
    """Price terms a recommendation states: `levels` by role (exact decimal strings), `trigger_op`, `price_condition`.

    price_condition is CONDITIONAL (waits for something), LIMIT (only a price limit), UNCLEAR (the wording does
    not say) or UNCONDITIONAL, and is given only for buy-side and sell-side actions. A LIMIT sell may still list a
    trigger that its reason mentions. A buy is UNCONDITIONAL only when it reads as immediate: no text, a size, or "now". A stop or target is never taken as the entry price.
    """
    sell_side = action in SELL_SIDE_ACTIONS
    if not sell_side:
        body = _STOP_THEN_WAIT_RE.sub(r"\1; ", body)
    levels, trigger_op, unexplained = _read_levels(action, body)
    out: Dict[str, Any] = {"levels": levels}
    if trigger_op:
        out["trigger_op"] = trigger_op
    if action not in BUY_SIDE_ACTIONS and not sell_side:
        return out
    if waiting:
        out["price_condition"] = "CONDITIONAL"
    elif not sell_side:
        out["price_condition"] = _buy_condition(body, levels, unexplained, now)
    elif "trigger" in levels or _CONDITION_RE.search(body):
        out["price_condition"] = "LIMIT" if "limit" in levels and _is_plain_limit_sell(action, body) else "CONDITIONAL"
    elif "limit" in levels or "max_price" in levels:
        out["price_condition"] = "LIMIT"
    elif unexplained:
        out["price_condition"] = "UNCLEAR"
    else:
        out["price_condition"] = "UNCONDITIONAL"
    out["needs_more_than_price"] = out["price_condition"] == "CONDITIONAL" and bool(_MORE_THAN_PRICE_RE.search(body))
    return out


def waiting_buy_reason(action: Any, condition: Any, state: Any) -> Optional[str]:
    """Why a buy's decision-time price is not its entry, or None when it is (or the call is not a buy).

    A buy on a trigger never counts as bought at the decision-time price. A limit buy does only when the quote
    was already inside the limit. A missing condition means the row predates the field and is scored as before;
    one that is present but not understood is unclear.
    """
    if condition is None or action not in BUY_SIDE_ACTIONS or condition == "UNCONDITIONAL":
        return None
    if condition == "LIMIT":
        return None if state == "CONDITION_MET" else "buy_limit_not_met"
    return "buy_on_trigger" if condition == "CONDITIONAL" else "buy_terms_unclear"


def evaluate_price_condition(reco: Dict[str, Any], spot: Any) -> Optional[str]:
    """Whether a recommendation's own price terms held at `spot`, the decision-time quote.

    NO_CONDITION, CONDITION_MET, AWAITING_TRIGGER, INVALIDATED (a waiting buy already at or below its own stop),
    NOT_EVALUABLE (no testable price, or price alone cannot prove it) or DATA_NOT_LIVE (no valid quote). It never
    means that a trade was made.
    """
    condition = reco.get("price_condition")
    if condition is None:
        return None
    if condition == "UNCONDITIONAL":
        return "NO_CONDITION"
    price = _parse_positive_decimal(spot)
    if price is None:
        return "DATA_NOT_LIVE"
    levels = reco.get("levels") or {}
    sell_side = reco.get("action") in SELL_SIDE_ACTIONS
    if sell_side and condition == "LIMIT":  # a trigger here belongs to the reason or a later step
        levels = {role: level for role, level in levels.items() if role != "trigger"}
    # A breakout buy normally starts below its future stop, so only a buy at or below the quote can be invalidated.
    if not sell_side and "stop" in levels and reco.get("trigger_op") != ">=" and price <= Decimal(levels["stop"]):
        return "INVALIDATED"
    tests: List[Tuple[Decimal, Optional[str]]] = []
    if "trigger" in levels:
        if not reco.get("trigger_op"):
            return "NOT_EVALUABLE"
        tests.append((Decimal(levels["trigger"]), reco.get("trigger_op")))
    if "limit" in levels:
        limit = Decimal(levels["limit"])
        if not sell_side:
            tests.append((limit, "<="))
        elif not tests:
            tests.append((limit, ">="))
        elif reco.get("trigger_op") == "<=" and limit > tests[0][0] and price >= limit:
            tests = [(limit, ">=")]  # "sell at limit $11, stop $9": either price is enough
    if "max_price" in levels:
        tests.append((Decimal(levels["max_price"]), "<="))
    if not tests or (condition == "CONDITIONAL" and not {"trigger", "limit"} & set(levels)):
        return "NOT_EVALUABLE"
    if not all(price >= lvl if op == ">=" else price <= lvl for lvl, op in tests):
        return "AWAITING_TRIGGER"
    # A limit being met does not prove a condition with no price of its own ("on hold", "insufficient cash").
    unproved = reco.get("needs_more_than_price") or (condition != "LIMIT" and "trigger" not in levels)
    return "NOT_EVALUABLE" if unproved else "CONDITION_MET"


def extract_chat_recommendations(
    response_text: str,
    known_tickers: Optional[set] = None,
    conflicts_out: Optional[List[Dict[str, Any]]] = None,
    unscored_out: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Extracts per-ticker `[ACTION] TICKER ... $price` bullets from the Actionable Recommendations section.

    Returns readable BUY/ADD/ACCUMULATE/TRIM/SELL/EXIT/REDUCE/HOLD/AVOID calls. A returned buy is scored only
    when it was immediate (see `waiting_buy_reason`). When
    `unscored_out` is given it receives the rest, each with a `record_class`: WATCH, NEGATED_BUY ("do not buy"),
    WAITING_BUY (a buy-on-trigger beside a sell of the same stock) or UNRESOLVED with an `unresolved_reason`
    (a bare EXECUTE verdict, an untracked ticker, unclear wording). UNRESOLVED text is kept, never guessed.

    Amendment A-1: a reply that recommends opposite directions for the same ticker (e.g. HOLD and
    TRIM UMAC) is self-contradictory, so none of that ticker's bullets are returned. Each blocked
    ticker is appended to `conflicts_out` (when given) as {"ticker", "actions"}.
    """
    if not isinstance(response_text, str) or not response_text:
        return []
    known = {str(t).strip().upper() for t in known_tickers} if known_tickers else None

    results: List[Dict[str, Any]] = []
    unscored: List[Dict[str, Any]] = []
    seen: set = set()

    def _item(action: str, raw: str, ticker: str, rest: str, line: str, waiting: bool = False) -> Dict[str, Any]:
        # The first $ figure is the level the bullet cites (stop / limit / target), NOT the spot
        # price at decision time, so it is kept as "level" and never used as the entry price.
        level_m = _PRICE_RE.search(rest)
        text = line.strip().lstrip("*-+ ").strip()
        out = {
            "ticker": ticker,
            "action": action,
            "level": _safe_float(level_m.group(1).replace(",", "")) if level_m else None,
            "text": text[:MAX_RECO_TEXT],
            "action_raw": raw[:80],
            **_read_price_terms(action, rest, waiting, raw == "BUY NOW"),
        }
        if len(text) > MAX_RECO_TEXT:
            out["text_truncated"] = True
        return out

    def _set_aside(record_class: str, item: Dict[str, Any], reason: Optional[str] = None) -> None:
        key = (item["ticker"], record_class)
        if key in seen or len(unscored) >= MAX_UNSCORED_PER_REPLY:
            return
        seen.add(key)
        item["record_class"] = record_class
        if reason:
            item["unresolved_reason"] = reason
        unscored.append(item)

    in_section = False
    for raw_line in response_text.splitlines():
        if _RECO_HEADING_RE.match(raw_line):
            in_section = True
            continue
        if not in_section:
            continue
        if _SECTION_END_RE.match(raw_line):
            in_section = False
            continue
        line = raw_line.replace("**", "").replace("__", "").replace("`", "")
        phrase = _PHRASE_BULLET_RE.match(line)
        m = phrase or _RECO_BULLET_RE.match(line)
        if phrase:
            bracketed = phrase.group("bracket") is not None
            raw = " ".join((phrase.group("bracket") or phrase.group("bare")).split())
        elif m and m.group("action") in _LOGGABLE_RECO_ACTIONS:
            raw = m.group("action")
            bracketed = f"[{raw}]" in line
        else:
            m = _UNREAD_BULLET_RE.match(line)
            if not m or not _ACTION_WORD_RE.search(m.group("bracket")):
                continue
            raw, bracketed = " ".join(m.group("bracket").split()), True
        ticker = m.group("ticker").upper().rstrip(".-")
        rest = m.group("rest") or ""
        if ticker in _NON_TICKER_LABELS:
            continue
        run = _CAPS_RUN_RE.match(rest) if not bracketed and ticker in _FILLER_WORDS else None
        if run:
            named = [t for t in run.group(0).split() if known is not None and t in known]
            if named:
                _set_aside("UNRESOLVED", _item("UNRESOLVED", raw, named[0], rest, line), "UNREADABLE_ACTION")
            continue
        if known is not None and ticker not in known:
            if bracketed:  # without brackets this is as likely to be prose as a ticker
                _set_aside("UNRESOLVED", _item("UNRESOLVED", raw, ticker, rest, line), "UNTRACKED_TICKER")
            continue

        waiting = bool(phrase and _WAITING_BUY_RE.fullmatch(raw))
        if phrase and _NEGATED_BUY_RE.fullmatch(raw):
            _set_aside("NEGATED_BUY", _item("AVOID", raw, ticker, rest, line))
            continue
        if phrase and _WATCH_RE.fullmatch(raw):
            _set_aside("WATCH", _item("WATCH", raw, ticker, rest, line))
            continue
        action = raw.split()[0] if (waiting or raw == "BUY NOW") else raw
        if action not in _LOGGABLE_RECO_ACTIONS:
            reason = "VERDICT_WITHOUT_DIRECTION" if raw == "EXECUTE" else "UNREADABLE_ACTION"
            _set_aside("UNRESOLVED", _item("UNRESOLVED", raw, ticker, rest, line), reason)
            continue
        if action in BUY_SIDE_ACTIONS and _BODY_NEGATED_BUY_RE.search(rest):
            _set_aside("UNRESOLVED", _item("UNRESOLVED", raw, ticker, rest, line), "CONTRADICTORY_BUY_WORDING")
            continue

        more, pos = _MORE_TICKERS_RE.match(rest), 0
        while more and known is not None and more.group(1) in known:
            _set_aside("UNRESOLVED", _item("UNRESOLVED", raw, more.group(1), rest, line), "SEVERAL_TICKERS_IN_ONE_BULLET")
            pos = more.end()
            more = _MORE_TICKERS_RE.match(rest, pos)

        item = _item(action, raw, ticker, rest, line, waiting)
        key = (ticker, action, item.get("price_condition") if action in BUY_SIDE_ACTIONS else None)
        if key in seen:
            continue
        seen.add(key)
        results.append(item)

    # "Trim now, buy back on a trigger" is one plan, not a contradiction: the call to act now stands.
    defensive = {r["ticker"] for r in results if _direction(r["action"]) == "DEFENSIVE"}
    for r in [r for r in results if r["ticker"] in defensive and _WAITING_BUY_RE.fullmatch(r["action_raw"])]:
        results.remove(r)
        _set_aside("WAITING_BUY", r)

    actions_by_ticker: Dict[str, set] = {}
    for r in results:
        actions_by_ticker.setdefault(r["ticker"], set()).add(r["action"])
    for u in unscored:  # "buy" and "do not buy" for one stock contradict each other
        if u["record_class"] == "NEGATED_BUY" and actions_by_ticker.get(u["ticker"], set()) & BUY_SIDE_ACTIONS:
            actions_by_ticker[u["ticker"]].add("AVOID")
    conflicted = {t for t, acts in actions_by_ticker.items() if len({_direction(a) for a in acts}) > 1}
    if conflicted:
        if conflicts_out is not None:
            for t in sorted(conflicted):
                conflicts_out.append({"ticker": t, "actions": sorted(actions_by_ticker[t])})
        results = [r for r in results if r["ticker"] not in conflicted]
        unscored = [u for u in unscored if u["ticker"] not in conflicted]
    if unscored_out is not None:
        unscored_out.extend(unscored)
    return results


_SA_KEYS = ("agreement_score_sa", "agreement_score", "s_a")
_SA_STATUS_VALUES = frozenset({"VALID", "MISSING", "INVALID"})
# Nested containers holding per-ticker, per-position, or per-subagent items rather than
# turn-level Council consensus S_A aliases. Descending into lists or these containers caused
# per-ticker scores (e.g. portfolio_snapshot[i].agreement_score_sa) to collide with
# risk_metrics.agreement_score_sa and falsely fail-closed the entire turn as INVALID.
_SA_SKIP_CONTAINERS = frozenset({
    "portfolio_snapshot",
    "positions",
    "holdings",
    "watchlist",
    "watched_tickers",
    "recommendations",
    "directives",
    "ticker_directives",
    "decisions",
    "actions",
    "active_orders",
    "trailing_stop_audit",
    "council_debate",
    "subagents",
    "per_ticker_sa",
    "agreement_score_by_ticker",
    "ticker_scores",
    "votes",
})
_SA_TEXT_RE = re.compile(
    r"(?:agreement[\s_]*score(?:[\s_]*\(?s[\s_]*a\)?)?|\bs[\s_]*a\b)\s*[:=]\s*\**\s*([^\s,;*`()\[\]]+)",
    re.IGNORECASE,
)


def _valid_sa(val: Any) -> Optional[float]:
    if isinstance(val, bool):
        return None
    f = _safe_float(val)
    return round(f, 4) if f is not None and 0.0 <= f <= 1.0 else None


def _collect_turn_sa_fields(node: Any, depth: int = 0) -> Tuple[List[Tuple[str, float]], List[Tuple[str, str]]]:
    """Collects turn-level S_A fields as `(valid_entries, invalid_entries)` with dotted paths.

    Traversal-order independent within depth `<= 6`. Skips lists and per-ticker/per-agent
    containers (`_SA_SKIP_CONTAINERS`) so item-level scores never collide with the turn-level
    consensus score (`risk_metrics.agreement_score_sa`).
    """
    valid_entries: List[Tuple[str, float]] = []
    invalid_entries: List[Tuple[str, str]] = []

    def _collect(cur: Any, cur_depth: int, prefix: str) -> None:
        if cur_depth > 6 or not isinstance(cur, dict):
            return
        for key, value in cur.items():
            key_str = str(key).strip()
            key_low = key_str.lower()
            path = f"{prefix}.{key_str}" if prefix else key_str
            if key_low in _SA_KEYS:
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                found = _valid_sa(value)
                if found is not None:
                    valid_entries.append((path, found))
                else:
                    invalid_entries.append((path, type(value).__name__ if isinstance(value, (dict, list)) else repr(value)[:40]))
            elif key_low in _SA_SKIP_CONTAINERS:
                continue
            elif isinstance(value, dict):
                _collect(value, cur_depth + 1, path)

    _collect(node, depth, "")
    return valid_entries, invalid_entries


def _find_sa_with_status(node: Any, depth: int = 0) -> Tuple[Optional[float], str]:
    """Search parsed payload JSON for all explicit turn-level S_A fields and classify as VALID, INVALID, or MISSING.

    Traversal-order independent and fail-closed within the permitted depth (`<= 6`):
    - `None` or blank string counts as absent.
    - Lists and per-ticker/per-agent containers (`_SA_SKIP_CONTAINERS`) are excluded so per-ticker
      scores do not conflict with turn-level `risk_metrics.agreement_score_sa`.
    - Any explicitly supplied malformed, non-finite, boolean, or out-of-range turn-level S_A value
      makes the payload `INVALID`, even if another alias contains a valid value.
    - Multiple valid turn-level S_A fields with differing numeric values fail closed as `INVALID`.
    - One valid value (or multiple aliases agreeing on the exact same value) returns `(score, "VALID")`.
    """
    valid_entries, invalid_entries = _collect_turn_sa_fields(node, depth=depth)
    valid_values = {v for _, v in valid_entries}
    if invalid_entries or len(valid_values) > 1:
        return None, "INVALID"
    if len(valid_values) == 1:
        return next(iter(valid_values)), "VALID"
    return None, "MISSING"


def diagnose_agreement_score_payload(raw_payload_json: Optional[str], response_text: str = "") -> str:
    """Returns a concise, secret-free diagnostic explaining why S_A was MISSING or INVALID."""
    if isinstance(raw_payload_json, str) and raw_payload_json.strip():
        try:
            parsed = json.loads(raw_payload_json)
        except ValueError:
            parsed = None
        if parsed is not None:
            valid_entries, invalid_entries = _collect_turn_sa_fields(parsed)
            valid_values = {v for _, v in valid_entries}
            if invalid_entries:
                details = ", ".join(f"{p}={v}" for p, v in invalid_entries[:4])
                return f"invalid payload value(s): {details}"
            if len(valid_values) > 1:
                details = ", ".join(f"{p}={v}" for p, v in valid_entries[:4])
                return f"conflicting turn-level payload values: {details}"
            if len(valid_values) == 1:
                return "valid"
    if isinstance(response_text, str) and response_text:
        bad_tokens = []
        for m in _SA_TEXT_RE.finditer(response_text):
            tok = m.group(1).rstrip(".:;")
            if tok and _valid_sa(tok) is None:
                bad_tokens.append(repr(tok)[:30])
        if bad_tokens:
            return f"invalid text token(s): {', '.join(bad_tokens[:3])}"
    return "no S_A field present"


def _find_sa(node: Any, depth: int = 0) -> Optional[float]:
    score, _ = _find_sa_with_status(node, depth=depth)
    return score


def extract_agreement_score_with_status(
    raw_payload_json: Optional[str],
    response_text: str = "",
) -> Tuple[Optional[float], str]:
    """Extract Council agreement score (S_A, 0..1) and explicit three-state status (`VALID`, `MISSING`, `INVALID`).

    Precedence:
    1. `raw_payload_json` (`risk_metrics.agreement_score_sa`, `Agreement_Score_Sa`, etc.).
       If the payload explicitly supplies an invalid S_A value (out-of-range, boolean, non-finite,
       or malformed), returns `(None, "INVALID")` immediately — a lower-precedence value in
       `response_text` is never allowed to silently override an invalid payload value.
    2. `response_text` explicit `"Agreement Score: ..."` / `"S_A = ..."` token when the payload
       did not supply an S_A field.
    3. `(None, "MISSING")` when neither source supplies an S_A field.
    """
    if isinstance(raw_payload_json, str) and raw_payload_json.strip():
        try:
            parsed_payload = json.loads(raw_payload_json)
        except ValueError:
            parsed_payload = None
        if parsed_payload is not None:
            found, status = _find_sa_with_status(parsed_payload)
            if status in ("VALID", "INVALID"):
                return found, status

    if isinstance(response_text, str) and response_text:
        saw_invalid_text = False
        for m in _SA_TEXT_RE.finditer(response_text):
            tok = m.group(1).rstrip(".:;")
            if not tok:
                continue
            found = _valid_sa(tok)
            if found is not None:
                return found, "VALID"
            saw_invalid_text = True
        if saw_invalid_text:
            return None, "INVALID"

    return None, "MISSING"


def extract_agreement_score(raw_payload_json: Optional[str], response_text: str = "") -> Optional[float]:
    """The Council's agreement score (S_A, 0..1) for a reply, or None when missing or invalid."""
    score, _ = extract_agreement_score_with_status(raw_payload_json, response_text)
    return score


def extract_agreement_basis(raw_payload_json: Optional[str]) -> Optional[str]:
    """Where the reply says its agreement score came from: "debate", "estimate", or None if unstated."""
    if not isinstance(raw_payload_json, str):
        return None
    m = re.search(r'"agreement_score_basis"\s*:\s*"(debate|estimate)"', raw_payload_json, re.IGNORECASE)
    return m.group(1).lower() if m else None


def _simultaneous_conflicts(entries: List[Dict[str, Any]]) -> Tuple[set, List[Dict[str, Any]]]:
    """(ids of excluded entries, conflict records) for one ticker called both ways in one session (A-1)."""
    def _ts(e: Dict[str, Any]) -> Any:
        return e.get("date") or e.get("timestamp") or e.get("timestamp_utc")

    def _session(e: Dict[str, Any]) -> str:
        sid = str(e.get("session_id") or "").strip()
        if sid:
            return sid
        # Fall back to an exact timestamp only; a bare date cannot tell one reply from two
        # separate decisions made the same day.
        ts = str(_ts(e) or "").strip()
        return ts if len(ts) > 10 else ""

    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for e in entries:
        ticker = _extract_ticker_from_entry(e)
        sess = _session(e)
        if ticker and sess:
            groups.setdefault((sess, ticker), []).append(e)

    excluded_ids: set = set()
    conflicts: List[Dict[str, Any]] = []
    for (sess, ticker), group in groups.items():
        actions = sorted({_extract_action_from_entry(e) for e in group})
        if len({_direction(a) for a in actions}) > 1:
            excluded_ids.update(id(e) for e in group)
            dt = _parse_entry_datetime_ny(_ts(group[0]))
            conflicts.append({
                "date": dt.date().isoformat() if dt else "",
                "ticker": ticker,
                "session_id": sess,
                "actions": actions,
                "row_count": len(group),
            })
    return excluded_ids, conflicts


def _logged_price_raw(entry: Dict[str, Any]) -> Any:
    """The decision-time price as stored, or None when none was saved."""
    votes = entry.get("votes") if isinstance(entry.get("votes"), dict) else {}
    candidates = (entry.get("price"), entry.get("price_at_eval"), entry.get("entry_price"), votes.get("price"))
    return next((v for v in candidates if v is not None and v != ""), None)


def dedupe_decision_entries(
    entries: List[Dict[str, Any]],
    change_ids: AbstractSet[int] = frozenset(),
) -> Tuple[List[Dict[str, Any]], int, List[Dict[str, Any]]]:
    """Amendment A-1 backtest hygiene, applied to oldest-first entries before scoring.

    1. Simultaneous conflicts: entries for one ticker from the same session (same session_id, or the
       same timestamp when no session_id) that point in opposite directions (e.g. HOLD + TRIM) are
       excluded, since one reply cannot be scored as both right and wrong.
    2. Duplicates: one entry per (date, ticker, action) is kept (the earliest). A call that returns to
       an earlier action (SELL, BUY, SELL) is also kept when its id() is in `change_ids` and its own price was
       saved. Without a price it would only repeat the earlier score.

    Returns (kept_entries, duplicates_removed, conflicting_sessions). Entries without a ticker pass
    through untouched (they are skipped during scoring anyway).
    """
    excluded_ids, conflicts = _simultaneous_conflicts(entries)
    kept: List[Dict[str, Any]] = []
    seen: set = set()
    duplicates = 0
    for e in entries:
        if id(e) in excluded_ids:
            continue
        ticker = _extract_ticker_from_entry(e)
        if ticker:
            dt = _parse_entry_datetime_ny(_entry_timestamp(e))
            key = (dt.date().isoformat() if dt else "", ticker, _extract_action_from_entry(e))
            if key in seen and not (id(e) in change_ids and _logged_price_raw(e) is not None):
                duplicates += 1
                continue
            seen.add(key)
        kept.append(e)
    return kept, duplicates, conflicts


def _parse_entry_datetime_ny(raw_date: Any) -> Optional[datetime]:
    """Parse a date or ISO-8601 timestamp into an aware America/New_York datetime.

    Aware timestamps (Z, +00:00, ±HH:MM) are converted to America/New_York so decisions
    logged around midnight UTC map to their actual NY session date across DST boundaries.
    RFC 3339 unknown-local offsets (-00:00) are rejected. Bare dates and legacy naive
    ISO timestamps are interpreted in America/New_York.
    """
    if not raw_date:
        return None
    s = str(raw_date).strip()
    if not s or s.endswith("-00:00"):
        return None
    if _DATE_ONLY_RE.match(s):
        try:
            return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=_NY_TZ)
        except ValueError:
            return None
    iso = f"{s[:-1]}+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(_NY_TZ)
    return dt.replace(tzinfo=_NY_TZ)


def _parse_entry_date(raw_date: Any) -> Optional[datetime]:
    """Parse timestamp into an America/New_York naive datetime for legacy callers."""
    dt = _parse_entry_datetime_ny(raw_date)
    return dt.replace(tzinfo=None) if dt is not None else None


def _parse_entry_date_ny(raw_date: Any) -> Optional[datetime]:
    """Parse timestamp into America/New_York naive datetime so UTC evening entries map to NY session date."""
    return _parse_entry_date(raw_date)


def _entry_timestamp(entry: Dict[str, Any]) -> Any:
    return entry.get("date") or entry.get("timestamp") or entry.get("timestamp_utc")


def _has_clock_time(entry: Dict[str, Any]) -> bool:
    """Whether the row says when in the day the call was made. A bare date cannot order two calls."""
    raw = str(_entry_timestamp(entry) or "").strip()
    return _parse_entry_datetime_ny(raw) is not None and not _DATE_ONLY_RE.match(raw)


def _entry_agreement_score_with_status(entry: Dict[str, Any]) -> Tuple[Optional[float], str]:
    """Return `(valid_sa_or_None, status)` where status is `VALID`, `INVALID`, or `MISSING`.

    Consumes both persisted `agreement_score_sa` and explicit `agreement_score_status`:
    - Valid stored score + matching `VALID` (or legacy absent status) -> `(score, "VALID")`.
    - Explicit stored `INVALID` status remains `(None, "INVALID")` even when `agreement_score_sa`
      is intentionally omitted.
    - Explicit stored `MISSING` status remains `(None, "MISSING")` when no score is stored.
    - Inconsistent combinations (e.g. stored `VALID` with no valid score, stored `MISSING` with a
      score, or unrecognized/non-string status) fail closed to `(None, "INVALID")`.
    - Legacy rows without `agreement_score_status` (or transitional `AVAILABLE`/`UNAVAILABLE`)
      retain safe fallback classification without coercing missing/invalid values to 0.0.
    """
    sources = (entry.get("scrutiny_audit"), entry, entry.get("votes"))

    valid_score: Optional[float] = None
    saw_invalid_raw = False
    for source in sources:
        if not isinstance(source, dict) or "agreement_score_sa" not in source:
            continue
        raw = source.get("agreement_score_sa")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        parsed = _valid_sa(raw)
        if parsed is not None:
            valid_score = parsed
        else:
            saw_invalid_raw = True
        break

    stored_status: Optional[str] = None
    legacy_status: Optional[str] = None
    saw_unknown_status = False
    for source in sources:
        if not isinstance(source, dict) or "agreement_score_status" not in source:
            continue
        raw_st = source.get("agreement_score_status")
        if raw_st is None or (isinstance(raw_st, str) and not raw_st.strip()):
            continue
        if isinstance(raw_st, str):
            norm_st = raw_st.strip().upper()
            if norm_st in _SA_STATUS_VALUES:
                stored_status = norm_st
            elif norm_st in ("AVAILABLE", "UNAVAILABLE"):
                legacy_status = norm_st
            else:
                saw_unknown_status = True
        else:
            saw_unknown_status = True
        break

    if saw_invalid_raw or saw_unknown_status:
        return None, "INVALID"

    if stored_status == "INVALID":
        return None, "INVALID"
    if stored_status == "VALID":
        return (valid_score, "VALID") if valid_score is not None else (None, "INVALID")
    if stored_status == "MISSING":
        return (None, "MISSING") if valid_score is None else (None, "INVALID")

    if legacy_status == "AVAILABLE":
        return (valid_score, "VALID") if valid_score is not None else (None, "INVALID")
    if legacy_status == "UNAVAILABLE":
        return (None, "MISSING") if valid_score is None else (None, "INVALID")

    # Legacy row with no stored agreement_score_status field
    if valid_score is not None:
        return valid_score, "VALID"
    return None, "MISSING"


def _entry_agreement_score(entry: Dict[str, Any]) -> Optional[float]:
    score, _ = _entry_agreement_score_with_status(entry)
    return score


def _canonical_utc_iso(raw: Any) -> Optional[str]:
    dt = _parse_strict_aware_utc(raw)
    return dt.isoformat() if dt is not None else None


def _contains_forbidden_evidence_key(node: Any, depth: int = 0) -> Optional[str]:
    if depth > 8:
        return "max_depth_exceeded"
    if isinstance(node, dict):
        for k, v in node.items():
            kl = str(k or "").strip().lower()
            if kl in _FORBIDDEN_EVIDENCE_KEYS:
                return kl
            nested = _contains_forbidden_evidence_key(v, depth + 1)
            if nested is not None:
                return nested
    elif isinstance(node, (list, tuple)):
        for item in node:
            nested = _contains_forbidden_evidence_key(item, depth + 1)
            if nested is not None:
                return nested
    return None


def _extract_market_obs_block(row: Optional[Dict[str, Any]], *, include_source: bool = False) -> Dict[str, Any]:
    """Extract spot and exact provenance from a contemporaneous snapshot row without inventing fields."""
    if not isinstance(row, dict):
        out: Dict[str, Any] = {
            "status": "UNAVAILABLE",
            "spot": None,
            "price_validity": "UNAVAILABLE",
            "freshness": "UNAVAILABLE",
            "observation_time_utc": None,
        }
        if include_source:
            out["price_source"] = None
        return out

    raw_spot = _safe_float(row.get("price"))
    spot = round(raw_spot, 6) if (raw_spot is not None and raw_spot > 0.0) else None
    validity = str(row.get("price_validity") or "").strip().upper() or "UNAVAILABLE"
    freshness = str(row.get("freshness") or "").strip().upper() or "UNAVAILABLE"
    obs_utc = _canonical_utc_iso(row.get("observation_time"))

    if spot is not None and validity == _VALID_PRICE_VALIDITY and freshness in _ACTIONABLE_FRESHNESS and obs_utc is not None:
        status = "AVAILABLE"
    elif spot is not None or validity != "UNAVAILABLE" or freshness != "UNAVAILABLE" or obs_utc is not None:
        status = "PARTIAL"
    else:
        status = "UNAVAILABLE"

    out = {
        "status": status,
        "spot": spot,
        "price_validity": validity,
        "freshness": freshness,
        "observation_time_utc": obs_utc,
    }
    if include_source:
        src = str(row.get("price_source") or "").strip()[:48]
        out["price_source"] = src or None
    return out


def validate_market_evidence_snapshot(evidence: Any) -> Dict[str, Any]:
    """Validate a bounded, market-only contemporaneous evidence snapshot; raises ValueError on violation."""
    if not isinstance(evidence, dict):
        raise ValueError("market_evidence must be a dictionary.")
    if evidence.get("schema_version") != MARKET_EVIDENCE_SCHEMA_VERSION:
        raise ValueError(f"Unsupported market_evidence schema_version: {evidence.get('schema_version')!r}")
    if _canonical_utc_iso(evidence.get("decision_timestamp_utc")) is None:
        raise ValueError("market_evidence.decision_timestamp_utc must be a strict aware UTC ISO-8601 string.")
    if not str(evidence.get("ticker") or "").strip():
        raise ValueError("market_evidence.ticker must be non-empty.")
    if not str(evidence.get("action") or "").strip():
        raise ValueError("market_evidence.action must be non-empty.")
    cov = evidence.get("coverage_status")
    if cov not in {"COMPLETE", "PARTIAL", "UNAVAILABLE"}:
        raise ValueError(f"Invalid market_evidence.coverage_status: {cov!r}")
    for req_section in ("ticker_observation", "spy_benchmark", "macro_context"):
        if not isinstance(evidence.get(req_section), dict):
            raise ValueError(f"market_evidence.{req_section} must be a dictionary.")
    bad_key = _contains_forbidden_evidence_key(evidence)
    if bad_key is not None:
        raise ValueError(f"Forbidden protected financial key in market_evidence: {bad_key!r}")
    encoded = json.dumps(evidence, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(encoded) > MAX_MARKET_EVIDENCE_BYTES:
        raise ValueError(
            f"market_evidence serialized size {len(encoded)} exceeds bound {MAX_MARKET_EVIDENCE_BYTES} bytes."
        )
    return evidence


def build_market_evidence_snapshot(
    *,
    decision_timestamp_utc: str,
    session_id: str,
    ticker: str,
    action: str,
    live_state: Optional[Dict[str, Any]] = None,
    precomputed_analytics: Optional[Dict[str, Any]] = None,
    snapshot_fingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a bounded, validated, market-only contemporaneous evidence snapshot for a logged recommendation.

    Records ONLY values present in the supplied decision-time `live_state` / `precomputed_analytics`:
    - Never fetches external market data or substitutes wall-clock timestamps for observation times.
    - Never copies portfolio balances, holdings, shares, cash, WAC, SSOT, or complete DATA_PACKET.
    - Explicitly marks absent provenance, telemetry, or macro items as unavailable.
    """
    ts_utc = _canonical_utc_iso(decision_timestamp_utc)
    if ts_utc is None:
        raise ValueError("decision_timestamp_utc must be a strict aware UTC ISO-8601 timestamp.")

    sym = str(ticker or "").strip().upper()[:16]
    act = str(action or "").strip().upper()[:24]
    sid = str(session_id or "").strip()[:128] or "UNAVAILABLE"
    fp_clean = str(snapshot_fingerprint or "").strip()[:64] or None
    fp_scope = SNAPSHOT_FINGERPRINT_SCOPE if fp_clean else "UNAVAILABLE"

    state_dict = dict(live_state) if isinstance(live_state, dict) else {}
    raw_status = str(state_dict.get("status") or "").strip().upper()
    if not raw_status and isinstance(precomputed_analytics, dict):
        reg_m = precomputed_analytics.get("regime")
        if isinstance(reg_m, dict):
            raw_status = str(reg_m.get("market_status") or "").strip().upper()
    market_status = raw_status if (raw_status and raw_status != "UNKNOWN") else "UNAVAILABLE"

    by_sym: Dict[str, Dict[str, Any]] = {}
    raw_tickers = state_dict.get("tickers")
    if isinstance(raw_tickers, list):
        for t in raw_tickers:
            if isinstance(t, dict) and t.get("ticker"):
                t_sym = str(t["ticker"]).strip().upper()
                if t_sym:
                    by_sym[t_sym] = t

    ticker_row = by_sym.get(sym)
    spy_row = by_sym.get(BENCHMARK_TICKER)
    vix_row = by_sym.get("^VIX")
    vvix_row = by_sym.get("^VVIX")

    # 1. Recommendation ticker spot + market-only telemetry (existing table fields only)
    ticker_obs = _extract_market_obs_block(ticker_row, include_source=True)
    telemetry: Dict[str, Any] = {}
    ticker_missing: List[str] = []

    if ticker_obs["spot"] is None:
        ticker_missing.append("spot")
    if ticker_obs["price_validity"] == "UNAVAILABLE":
        ticker_missing.append("price_validity")
    if ticker_obs["freshness"] == "UNAVAILABLE":
        ticker_missing.append("freshness")
    if ticker_obs["observation_time_utc"] is None:
        ticker_missing.append("observation_time_utc")

    t_dict = ticker_row if isinstance(ticker_row, dict) else {}
    t_actionable = (
        ticker_obs["spot"] is not None
        and ticker_obs["price_validity"] == _VALID_PRICE_VALIDITY
        and ticker_obs["freshness"] in _ACTIONABLE_FRESHNESS
    )

    def _pos_float(key: str, digits: int = 4) -> Optional[float]:
        v = _safe_float(t_dict.get(key))
        return round(v, digits) if (v is not None and v > 0.0) else None

    def _any_float(key: str, digits: int = 4) -> Optional[float]:
        if key not in t_dict or t_dict.get(key) is None:
            return None
        v = _safe_float(t_dict.get(key))
        return round(v, digits) if v is not None else None

    # False means the feed had no volume history and filled in a neutral 1.0
    rvol_val = None if t_dict.get("rvol_measured") is False else _pos_float("rvol", 3)
    vwap_val = _pos_float("vwap", 4)
    dist_vwap = _any_float("distance_from_vwap", 3) if vwap_val is not None else None
    gex_val = _any_float("net_gex_total", 4) if (t_actionable or ("net_gex_total" in t_dict and _any_float("net_gex_total", 4) not in (None, 0.0))) else None
    posture_raw = str(t_dict.get("dealer_posture") or "").strip().upper()[:32]
    dealer_posture = posture_raw if (posture_raw and (t_actionable or posture_raw != "NEUTRAL")) else None
    gamma_flip = _pos_float("gamma_flip_price", 4)
    rsi_raw = _safe_float(t_dict.get("rsi"))
    rsi_val = round(rsi_raw, 2) if (rsi_raw is not None and 0.0 < rsi_raw <= 100.0) else None
    atr_pct = _pos_float("atr_percent", 3)
    sess_chg = _any_float("session_change_pct", 3) if t_actionable or ("session_change_pct" in t_dict and t_dict.get("session_change_pct") is not None) else None
    gap_pct = _any_float("gap_percent", 3) if "gap_percent" in t_dict and t_dict.get("gap_percent") is not None else None
    trend_val = str(t_dict.get("trend") or "").strip()[:32] or None
    signal_val = str(t_dict.get("signal") or "").strip()[:48] or None
    raw_score = t_dict.get("score")
    score_val = int(raw_score) if (isinstance(raw_score, int) and not isinstance(raw_score, bool) and t_actionable) else None

    telemetry = {
        "rvol": rvol_val,
        "vwap": vwap_val,
        "distance_from_vwap": dist_vwap,
        "net_gex_total": gex_val,
        "dealer_posture": dealer_posture,
        "gamma_flip_price": gamma_flip,
        "rsi": rsi_val,
        "atr_percent": atr_pct,
        "session_change_pct": sess_chg,
        "gap_percent": gap_pct,
        "trend": trend_val,
        "signal": signal_val,
        "score": score_val,
    }
    for key in ("rvol", "vwap", "net_gex_total", "dealer_posture", "rsi", "atr_percent"):
        if telemetry.get(key) is None:
            ticker_missing.append(f"telemetry.{key}")

    ticker_obs["telemetry"] = telemetry
    ticker_obs["missing_fields"] = ticker_missing

    # 2. SPY benchmark spot & provenance
    spy_obs = _extract_market_obs_block(spy_row, include_source=False)

    # 3. Contemporaneous macro context (regime + VIX/VVIX with actual freshness & observation times)
    reg_block = precomputed_analytics.get("regime") if isinstance(precomputed_analytics, dict) else None
    reg_dict = reg_block if isinstance(reg_block, dict) else {}

    vix_obs = _extract_market_obs_block(vix_row, include_source=False)
    vvix_obs = _extract_market_obs_block(vvix_row, include_source=False)

    # If ^VIX/^VVIX row was not in live_state.tickers, allow precomputed value ONLY with explicit UNAVAILABLE provenance.
    if vix_obs["spot"] is None:
        reg_vix = _safe_float(reg_dict.get("vix"))
        if reg_vix is not None and reg_vix > 0.0:
            vix_obs["spot"] = round(reg_vix, 2)
            vix_obs["status"] = "PARTIAL"
    if vvix_obs["spot"] is None:
        reg_vvix = _safe_float(reg_dict.get("vvix"))
        if reg_vvix is not None and reg_vvix > 0.0:
            vvix_obs["spot"] = round(reg_vvix, 2)
            vvix_obs["status"] = "PARTIAL"

    valid_regimes = {"BULL_QUIET", "BULL_VOLATILE", "BEAR_QUIET", "BEAR_VOLATILE", "NEUTRAL"}
    raw_vol_state = str(reg_dict.get("volatility_state") or "").strip().upper()
    if raw_vol_state not in valid_regimes:
        regime_val = "UNAVAILABLE"
    elif raw_vol_state == "NEUTRAL" and vix_obs["spot"] is None and spy_obs["status"] != "AVAILABLE":
        regime_val = "UNAVAILABLE"
    else:
        regime_val = raw_vol_state

    raw_vol_reg = str(reg_dict.get("volatility_regime") or "").strip().upper()[:32]
    vol_regime_val = raw_vol_reg if (raw_vol_reg and regime_val != "UNAVAILABLE") else "UNAVAILABLE"

    macro_missing: List[str] = []
    if regime_val == "UNAVAILABLE":
        macro_missing.append("regime")
    if vix_obs["spot"] is None:
        macro_missing.append("vix")
    elif vix_obs["observation_time_utc"] is None or vix_obs["freshness"] == "UNAVAILABLE":
        macro_missing.append("vix_provenance")
    if vvix_obs["spot"] is None:
        macro_missing.append("vvix")
    elif vvix_obs["observation_time_utc"] is None or vvix_obs["freshness"] == "UNAVAILABLE":
        macro_missing.append("vvix_provenance")

    if regime_val != "UNAVAILABLE" and vix_obs["status"] == "AVAILABLE":
        macro_status = "AVAILABLE" if vvix_obs["status"] == "AVAILABLE" else "PARTIAL"
    elif regime_val != "UNAVAILABLE" or vix_obs["spot"] is not None or vvix_obs["spot"] is not None:
        macro_status = "PARTIAL"
    else:
        macro_status = "UNAVAILABLE"

    macro_context = {
        "status": macro_status,
        "regime": regime_val,
        "volatility_regime": vol_regime_val,
        "vix": vix_obs,
        "vvix": vvix_obs,
        "missing_fields": macro_missing,
    }

    # 4. Overall coverage classification (COMPLETE / PARTIAL / UNAVAILABLE)
    missing_components: List[str] = []
    core_telemetry_present = all(telemetry.get(k) is not None for k in ("rvol", "vwap", "net_gex_total"))
    if ticker_obs["status"] != "AVAILABLE":
        missing_components.append("ticker_observation")
    if not core_telemetry_present:
        for k in ("rvol", "vwap", "net_gex_total"):
            if telemetry.get(k) is None:
                missing_components.append(f"ticker_telemetry:{k}")
    if spy_obs["status"] != "AVAILABLE":
        missing_components.append("spy_benchmark")
    if regime_val == "UNAVAILABLE":
        missing_components.append("regime")
    if vix_obs["status"] != "AVAILABLE":
        missing_components.append("vix")

    has_any_evidence = (
        ticker_obs["status"] != "UNAVAILABLE"
        or any(v is not None for v in telemetry.values())
        or spy_obs["status"] != "UNAVAILABLE"
        or macro_status != "UNAVAILABLE"
    )
    if not has_any_evidence:
        coverage_status = "UNAVAILABLE"
    elif not missing_components:
        coverage_status = "COMPLETE"
    else:
        coverage_status = "PARTIAL"

    evidence = {
        "schema_version": MARKET_EVIDENCE_SCHEMA_VERSION,
        "decision_timestamp_utc": ts_utc,
        "session_id": sid,
        "snapshot_fingerprint": fp_clean,
        "snapshot_fingerprint_scope": fp_scope,
        "ticker": sym,
        "action": act,
        "market_status": market_status,
        "ticker_observation": ticker_obs,
        "spy_benchmark": spy_obs,
        "macro_context": macro_context,
        "coverage_status": coverage_status,
        "missing_components": missing_components,
    }
    return validate_market_evidence_snapshot(evidence)


def classify_market_evidence_coverage(entry: Dict[str, Any], votes: Optional[Dict[str, Any]] = None) -> str:
    """Return `COMPLETE`, `PARTIAL`, or `UNAVAILABLE` for a decision_log row (legacy-safe)."""
    raw = None
    if isinstance(votes, dict) and "market_evidence" in votes:
        raw = votes.get("market_evidence")
    elif isinstance(entry, dict) and "market_evidence" in entry:
        raw = entry.get("market_evidence")
    if not isinstance(raw, dict):
        return "UNAVAILABLE"
    try:
        validated = validate_market_evidence_snapshot(raw)
        return str(validated.get("coverage_status") or "UNAVAILABLE")
    except ValueError:
        return "UNAVAILABLE"


def _predates_market_evidence_capture(entry: Dict[str, Any]) -> bool:
    """True when the decision was logged before snapshots existed. An unreadable time is never explained away."""
    logged_at = _parse_entry_datetime_ny(_entry_timestamp(entry))
    return logged_at is not None and logged_at.date() < MARKET_EVIDENCE_CAPTURE_START


def _final_bars(hist_df: Any) -> Optional[Tuple[Any, List[date]]]:
    """Oldest-first daily bars with a final close, and their unique NY dates. Today's bar may still move."""
    if hist_df is None or getattr(hist_df, "empty", True) or "Close" not in hist_df.columns:
        return None
    try:
        df = hist_df[hist_df["Close"] > 0].sort_index()
        today = datetime.now(_NY_TZ).date()
        bar_dates = [
            ts.tz_convert(_NY_TZ).date() if getattr(ts, "tzinfo", None) is not None else ts.date()
            for ts in df.index
        ]
        # Keep strictly prior sessions and deduplicate any repeated exchange dates (keep latest row).
        last_idx_by_date: Dict[date, int] = {}
        for idx, d in enumerate(bar_dates):
            if d < today:
                last_idx_by_date[d] = idx
        if not last_idx_by_date:
            return None
        kept_dates = sorted(last_idx_by_date.keys())
        kept_positions = [last_idx_by_date[d] for d in kept_dates]
        return df.iloc[kept_positions], kept_dates
    except Exception:
        return None


def _parse_positive_decimal(val: Any) -> Optional[Decimal]:
    """Parse a strictly positive finite Decimal (rejects bool, NaN, inf, <=0, malformed)."""
    if val is None or isinstance(val, bool):
        return None
    try:
        dec = val if isinstance(val, Decimal) else Decimal(str(val).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    return dec if (dec.is_finite() and dec > 0) else None


def _resolve_friction_model(
    friction_pct: Optional[float] = None,
    notional_eur: Optional[Any] = None,
) -> Dict[str, Any]:
    """Resolve percentage round-trip friction cost from explicit override or broker_fees."""
    default_notional_dec: Optional[Decimal] = None
    if notional_eur is not None:
        default_notional_dec = _parse_positive_decimal(notional_eur)
        if default_notional_dec is None:
            raise ValueError("notional_eur must be a finite positive number")

    if friction_pct is not None:
        val = _safe_float(friction_pct)
        if val is None or val < 0.0:
            raise ValueError("friction_pct must be a finite non-negative number")
        return {
            "source": "explicit_override",
            "nordea_level": None,
            "us_round_trip_pct": round(val, 4),
            "min_fee_eur_per_trade": None,
            "min_fee_breakeven_notional_eur": None,
            "default_notional_eur": float(default_notional_dec) if default_notional_dec is not None else None,
            "excludes_min_fee_floor": True,
        }
    if _broker_round_trip_costs is not None:
        try:
            costs = _broker_round_trip_costs()
            rt = _safe_float(costs.get("us_round_trip_pct"))
            level = costs.get("nordea_level")
            if rt is not None and rt >= 0.0:
                breakeven = None
                if level in _NORDEA_US_FEES:
                    rate, minimum = _NORDEA_US_FEES[level]
                    if rate > 0:
                        breakeven = round(float(minimum / rate), 2)
                return {
                    "source": "broker_fees",
                    "nordea_level": level,
                    "us_round_trip_pct": round(rt, 4),
                    "min_fee_eur_per_trade": costs.get("min_fee_eur_per_trade"),
                    "min_fee_breakeven_notional_eur": breakeven,
                    "default_notional_eur": float(default_notional_dec) if default_notional_dec is not None else None,
                    "excludes_min_fee_floor": default_notional_dec is None,
                }
        except Exception:
            pass
    return {
        "source": "default_hurdle",
        "nordea_level": None,
        "us_round_trip_pct": round(float(DEFAULT_US_FRICTION_HURDLE_PCT), 4),
        "min_fee_eur_per_trade": None,
        "min_fee_breakeven_notional_eur": None,
        "default_notional_eur": float(default_notional_dec) if default_notional_dec is not None else None,
        "excludes_min_fee_floor": True,
    }


def _action_friction_pct(
    action: str,
    round_trip_pct: float,
    friction_model: Optional[Dict[str, Any]] = None,
    row_notional_eur: Optional[Decimal] = None,
) -> Tuple[float, bool, Optional[float]]:
    """Estimated percentage execution friction by action class, applying Nordea EUR minimum fee floor
    with exact Decimal arithmetic when a positive EUR notional is supplied or logged.

    Returns (applied_friction_pct, min_fee_floor_applied, notional_eur_used).
    """
    act = str(action or "").strip().upper()
    if act not in _OPENING_ORDER_ACTIONS and act not in _CLOSING_ORDER_ACTIONS:
        return 0.0, False, float(row_notional_eur) if row_notional_eur is not None else None

    if (
        row_notional_eur is not None
        and isinstance(friction_model, dict)
        and friction_model.get("source") == "broker_fees"
        and friction_model.get("nordea_level") in _NORDEA_US_FEES
    ):
        rate, minimum = _NORDEA_US_FEES[friction_model["nordea_level"]]
        comm_eur = max(row_notional_eur * rate, minimum)
        one_way_pct = (
            (comm_eur / row_notional_eur)
            + _BROKER_CURRENCY_FEE
            + (_BROKER_ROUND_TRIP_SPREAD / Decimal("2"))
        ) * Decimal("100")
        total_pct = (one_way_pct * Decimal("2")) if act in _OPENING_ORDER_ACTIONS else one_way_pct
        return float(total_pct), True, float(row_notional_eur)

    pct = round_trip_pct if act in _OPENING_ORDER_ACTIONS else (round_trip_pct / 2.0)
    return pct, False, float(row_notional_eur) if row_notional_eur is not None else None


def _bar_close_on_date(bars: Optional[Tuple[Any, List[date]]], target: date) -> Optional[float]:
    """Exact-date adjusted closing price from final bars; None when absent or non-positive."""
    if bars is None:
        return None
    df, dates = bars
    if not dates:
        return None
    idx = bisect_left(dates, target)
    if idx >= len(dates) or dates[idx] != target:
        return None
    val = _adjusted_bar_value(df, idx, "Close")
    return val if (val is not None and val > 0) else None


def _bar_adj_ratio(df: Any, pos: int) -> float:
    """Adjustment multiplier turning unadjusted OHLC at `pos` into total-return adjusted basis.

    - If `Adj Close` is present alongside `Close`, returns `Adj Close[pos] / Close[pos]`.
    - Otherwise assumes `Close` is already adjusted (e.g. `yfinance` `auto_adjust=True`) and
      reconstructs the backward split + dividend factor applied to unadjusted prices recorded at
      `pos` by actions occurring strictly after `pos` (`k > pos`).
    """
    if "Adj Close" in df.columns and "Close" in df.columns:
        raw_c = _safe_float(df["Close"].iloc[pos])
        adj_c = _safe_float(df["Adj Close"].iloc[pos])
        if raw_c and raw_c > 0 and adj_c and adj_c > 0:
            return adj_c / raw_c
        return 1.0

    has_splits = "Stock Splits" in df.columns
    has_divs = "Dividends" in df.columns
    if not has_splits and not has_divs:
        return 1.0

    n_rows = len(df)
    cum_split = 1.0
    cum_div = 1.0
    for k in range(n_rows - 1, pos, -1):
        if has_splits:
            sp = _safe_float(df["Stock Splits"].iloc[k])
            if sp is not None and sp > 0:
                cum_split *= sp
        if has_divs and k > 0:
            div = _safe_float(df["Dividends"].iloc[k])
            if div is not None and div > 0:
                prev_adj_close = _safe_float(df["Close"].iloc[k - 1])
                if prev_adj_close is not None and prev_adj_close > 0 and cum_div > 0:
                    pre_later_div_close = prev_adj_close / cum_div
                    div_ratio = pre_later_div_close / (pre_later_div_close + div)
                    if 0.0 < div_ratio <= 1.0:
                        cum_div *= div_ratio
    if cum_split <= 0 or not math.isfinite(cum_split):
        return 1.0
    return cum_div / cum_split


def _adjusted_bar_value(df: Any, pos: int, col: str) -> Optional[float]:
    """Price at `pos` on a consistent split- and dividend-adjusted basis."""
    if col == "Close" and "Adj Close" in df.columns:
        adj_c = _safe_float(df["Adj Close"].iloc[pos])
        if adj_c is not None and adj_c > 0:
            return adj_c
    raw_val = _safe_float(df[col].iloc[pos]) if col in df.columns else None
    if raw_val is None or raw_val <= 0:
        return None
    if "Adj Close" in df.columns:
        ratio = _bar_adj_ratio(df, pos)
        return raw_val * ratio
    return raw_val


def _is_price_basis_mismatch(df: Any, anchor_pos: int, normalized_entry_price: float) -> bool:
    """Detect unexplained corporate-action basis discrepancies on the anchor session."""
    anchor_close = _adjusted_bar_value(df, anchor_pos, "Close")
    if anchor_close is None or anchor_close <= 0:
        return False
    anchor_high = _adjusted_bar_value(df, anchor_pos, "High") if "High" in df.columns else None
    anchor_low = _adjusted_bar_value(df, anchor_pos, "Low") if "Low" in df.columns else None
    ref_hi = max(anchor_close, anchor_high) if anchor_high else anchor_close
    ref_lo = min(anchor_close, anchor_low) if anchor_low else anchor_close
    return (
        normalized_entry_price >= ref_hi * _PRICE_BASIS_MISMATCH_UPPER_RATIO
        or normalized_entry_price <= ref_lo * _PRICE_BASIS_MISMATCH_LOWER_RATIO
    )


def _cluster_weighted_hoeffding_ci95_pct(
    clusters: Sequence[Tuple[int, float]],
    alpha: float = _HOEFFDING_ALPHA_95,
) -> Optional[List[float]]:
    """Distribution-free, cluster-weighted two-sided Hoeffding confidence interval in percentage points.

    Conditional on independence between strictly disjoint market-window clusters g = 1..G:
      - m_g: number of recommendations in cluster g
      - p_g: observed hit proportion in cluster g (in [0, 1])
      - n = sum(m_g), w_g = m_g / n, p_hat = sum(w_g * p_g)
      - epsilon = sqrt((ln(2 / alpha) / 2) * sum(w_g^2))
      - interval = [max(0, p_hat - epsilon), min(1, p_hat + epsilon)]

    Requires at least 2 valid disjoint clusters (G >= 2). Non-overlapping calendar windows do not
    prove statistical independence; persistent market-wide or macroeconomic autocorrelation may
    remain across disjoint clusters.
    """
    if len(clusters) < 2 or not (math.isfinite(alpha) and 0.0 < alpha < 1.0):
        return None
    total_n = 0
    for m_g, p_g in clusters:
        if (
            isinstance(m_g, bool)
            or not isinstance(m_g, int)
            or m_g <= 0
            or isinstance(p_g, bool)
            or not isinstance(p_g, (int, float))
            or not math.isfinite(float(p_g))
            or not (0.0 <= float(p_g) <= 1.0)
        ):
            return None
        total_n += m_g
    if total_n <= 0:
        return None

    p_hat = 0.0
    sum_w_sq = 0.0
    for m_g, p_g in clusters:
        w_g = float(m_g) / float(total_n)
        p_hat += w_g * float(p_g)
        sum_w_sq += w_g * w_g

    eps = math.sqrt((math.log(2.0 / alpha) / 2.0) * sum_w_sq)
    lo = max(0.0, p_hat - eps) * 100.0
    hi = min(1.0, p_hat + eps) * 100.0
    return [round(lo, 1), round(hi, 1)]


def _percentile(sorted_vals: List[float], q: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 2)
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(sorted_vals[lo], 2)
    frac = pos - lo
    return round(sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac, 2)


def _max_non_overlapping_interval_count(intervals: List[Tuple[str, str]]) -> int:
    """Order-independent maximum cardinality of mutually disjoint closed intervals (earliest-finish greedy)."""
    if not intervals:
        return 0
    ordered = sorted(intervals, key=lambda w: (w[1], w[0]))
    count = 0
    last_end = ""
    for s_date, e_date in ordered:
        if not last_end or s_date > last_end:
            count += 1
            last_end = e_date
    return count


def _disjoint_market_window_clusters(
    items: List[Tuple[str, str, float]],
) -> List[Tuple[int, float]]:
    """Partition `(start_date, end_date, hit_int)` records into disjoint market-window clusters.

    Two observations fall in the same cluster if their 5-session market evaluation windows intersect
    (directly or transitively), regardless of ticker. Sorting by `(start_date, end_date)` yields a
    canonical, order-independent partition of `(m_g, p_g)` pairs with zero shared calendar sessions
    between distinct clusters.
    """
    if not items:
        return []
    ordered = sorted(items, key=lambda x: (x[0], x[1]))
    clusters: List[Tuple[int, float]] = []
    cur_end = ordered[0][1]
    cur_size = 1
    cur_hits = ordered[0][2]
    for s_date, e_date, hit_int in ordered[1:]:
        if s_date <= cur_end:
            cur_size += 1
            cur_hits += hit_int
            if e_date > cur_end:
                cur_end = e_date
        else:
            clusters.append((cur_size, min(1.0, float(cur_hits) / float(cur_size))))
            cur_end = e_date
            cur_size = 1
            cur_hits = hit_int
    clusters.append((cur_size, min(1.0, float(cur_hits) / float(cur_size))))
    return clusters


def _effective_independent_stats(evaluated: List[Dict[str, Any]], by_stock_day: bool = False) -> Dict[str, Any]:
    """Quantify cross-ticker and same-ticker market-window overlap and cluster-weighted Hoeffding uncertainty.

    - Partitions all evaluated recommendations across all tickers into strictly non-overlapping
      market-window clusters (`overlapping_window_clusters = G`) with actual `(m_g, p_g)`.
    - Reports Kish unequal-cluster effective sample size `n^2 / sum(m_g^2) <= G` as an overlap
      concentration metric (not substituted directly into a Wilson formula).
    - Reports a distribution-free, cluster-weighted 95% Hoeffding interval centred on the
      recommendation-weighted hit rate `p_hat = sum(w_g * p_g)` when `G >= 2`, conditional on
      independence between disjoint clusters. Non-overlapping calendar windows do not prove
      independence; persistent market-wide or macroeconomic autocorrelation may remain across
      disjoint windows.
    - When `G < 2`, marks `hit_rate_ci95_pct` as `None` with an explicit unavailability reason.
    - With `by_stock_day`, all calls on one ticker and day count as one observation (their mean hit), so a
      stock whose call changed often does not add evidence.
    - Strictly deterministic and independent of input row order.
    """
    n = len(evaluated)
    if n == 0:
        return {
            "evaluated_count": 0,
            "distinct_decision_dates": 0,
            "distinct_session_dates": 0,
            "overlapping_window_clusters": 0,
            "max_non_overlapping_windows": 0,
            "overlapping_window_count": 0,
            "overlapping_same_ticker_count": 0,
            "overlapping_cross_ticker_count": 0,
            "effective_independent_count": 0,
            "ci_method": "unavailable",
            "ci_assumption": "conditional_on_independence_between_disjoint_clusters",
            "ci_limitation": "non_overlapping_windows_do_not_prove_independence_macro_autocorrelation_may_persist",
            "hit_rate_ci95_pct": None,
            "hit_rate_ci95_spans_50": None,
            "hit_rate_ci95_unavailable_reason": "no_evaluated_observations",
            "small_sample_warning": True,
        }

    all_intervals: List[Tuple[str, str]] = []
    cluster_items: List[Tuple[str, str, float]] = []
    stock_day_hits: Dict[Tuple[str, str, str, str], List[int]] = {}
    by_ticker: Dict[str, List[Tuple[str, str]]] = {}
    distinct_decision_dates: set = set()
    distinct_session_dates: set = set()

    for e in evaluated:
        tk = str(e.get("ticker") or "").strip().upper()
        d_date = str(e.get("date") or "").strip()
        s_date = str(e.get("benchmark_start_date") or d_date).strip()
        e_date = str(e.get("benchmark_end_date") or s_date).strip()
        if s_date and e_date and e_date < s_date:
            s_date, e_date = e_date, s_date
        if d_date:
            distinct_decision_dates.add(d_date)
        if s_date:
            distinct_session_dates.add(s_date)
        interval = (s_date, e_date)
        hit_int = 1 if e.get("hit") else 0
        all_intervals.append(interval)
        if by_stock_day:
            stock_day_hits.setdefault((tk, d_date, s_date, e_date), []).append(hit_int)
        else:
            cluster_items.append((s_date, e_date, hit_int))
        by_ticker.setdefault(tk, []).append(interval)

    cluster_items.extend((s, e, sum(hits) / len(hits)) for (_, _, s, e), hits in sorted(stock_day_hits.items()))
    clusters = _disjoint_market_window_clusters(cluster_items)
    cluster_sizes = [m_g for m_g, _ in clusters]
    cluster_count = len(clusters)
    max_non_overlap = _max_non_overlapping_interval_count(all_intervals)
    same_ticker_non_overlap = sum(_max_non_overlapping_interval_count(ws) for ws in by_ticker.values())

    sum_sq = sum(m * m for m in cluster_sizes)
    kish_effective_n = (float(sum(cluster_sizes) ** 2) / float(sum_sq)) if sum_sq > 0 else 0.0
    eff_rounded = round(kish_effective_n, 2)
    effective_n_out: Any = int(round(eff_rounded)) if abs(eff_rounded - round(eff_rounded)) < 1e-9 else eff_rounded

    if cluster_count >= 2:
        ci95 = _cluster_weighted_hoeffding_ci95_pct(clusters, alpha=_HOEFFDING_ALPHA_95)
        spans_50: Optional[bool] = bool(ci95[0] <= 50.0 <= ci95[1]) if ci95 is not None else None
        ci_method = "cluster_weighted_hoeffding_95" if ci95 is not None else "unavailable"
        unavailable_reason: Optional[str] = None if ci95 is not None else "unable_to_compute_cluster_hoeffding_ci"
    else:
        ci95 = None
        spans_50 = None
        ci_method = "unavailable"
        unavailable_reason = "fewer_than_2_non_overlapping_market_window_clusters"

    return {
        "evaluated_count": n,
        "distinct_decision_dates": len(distinct_decision_dates),
        "distinct_session_dates": len(distinct_session_dates),
        "overlapping_window_clusters": cluster_count,
        "max_non_overlapping_windows": max_non_overlap,
        "overlapping_window_count": max(0, n - cluster_count),
        "overlapping_same_ticker_count": max(0, n - same_ticker_non_overlap),
        "overlapping_cross_ticker_count": max(0, same_ticker_non_overlap - cluster_count),
        "effective_independent_count": effective_n_out,
        "ci_method": ci_method,
        "ci_assumption": "conditional_on_independence_between_disjoint_clusters",
        "ci_limitation": "non_overlapping_windows_do_not_prove_independence_macro_autocorrelation_may_persist",
        "hit_rate_ci95_pct": ci95,
        "hit_rate_ci95_spans_50": spans_50,
        "hit_rate_ci95_unavailable_reason": unavailable_reason,
        "small_sample_warning": (ci95 is None) or bool(spans_50) or (kish_effective_n < 20.0),
    }


def _return_distribution_summary(evaluated: List[Dict[str, Any]]) -> Dict[str, Optional[float]]:
    net_vals = sorted(
        float(e["net_directional_ret_5d_pct"])
        for e in evaluated
        if _safe_float(e.get("net_directional_ret_5d_pct")) is not None
    )
    if not net_vals:
        return {
            "median_net_directional_5d_pct": None,
            "p10_net_directional_5d_pct": None,
            "p90_net_directional_5d_pct": None,
            "worst_net_directional_5d_pct": None,
            "best_net_directional_5d_pct": None,
        }
    return {
        "median_net_directional_5d_pct": _percentile(net_vals, 0.50),
        "p10_net_directional_5d_pct": _percentile(net_vals, 0.10),
        "p90_net_directional_5d_pct": _percentile(net_vals, 0.90),
        "worst_net_directional_5d_pct": round(net_vals[0], 2),
        "best_net_directional_5d_pct": round(net_vals[-1], 2),
    }


def _extract_entry_regime(item: Dict[str, Any], votes: Dict[str, Any]) -> str:
    """Return contemporaneous decision-time regime if logged, otherwise explicit UNKNOWN."""
    raw = votes.get("regime") if isinstance(votes, dict) and votes.get("regime") else item.get("regime")
    if not raw and isinstance(votes, dict):
        ev = votes.get("market_evidence")
        if isinstance(ev, dict) and isinstance(ev.get("macro_context"), dict):
            ev_reg = ev["macro_context"].get("regime")
            if isinstance(ev_reg, str) and ev_reg.strip().upper() not in ("", "UNAVAILABLE", "UNKNOWN"):
                raw = ev_reg
    if not isinstance(raw, str):
        return "UNKNOWN"
    cleaned = raw.strip().upper()
    return cleaned if (cleaned and cleaned != "UNAVAILABLE") else "UNKNOWN"


def _agreement_score_bucket(sa: Optional[float]) -> Optional[str]:
    if sa is None:
        return None
    if sa < 0.60:
        return "<0.60"
    if sa < 0.80:
        return "0.60-0.79"
    return ">=0.80"


def _benchmark_return_pct(bars: Optional[Tuple[Any, List[date]]], start: date, end: date) -> Optional[float]:
    """Benchmark close-to-close return between exact trading dates; None if either observation is missing."""
    if bars is None or end < start:
        return None
    first = _bar_close_on_date(bars, start)
    last = _bar_close_on_date(bars, end)
    if not first or not last:
        return None
    return (last / first - 1.0) * 100.0


def _parse_strict_aware_utc(raw: Any) -> Optional[datetime]:
    """Parse a strict aware ISO-8601 source observation timestamp into UTC; rejects naive and -00:00."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or s.endswith("-00:00"):
        return None
    iso = f"{s[:-1]}+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _extract_spot_provenance(item: Dict[str, Any], votes: Dict[str, Any]) -> Dict[str, Any]:
    """Extract stock and SPY observation provenance fields without substituting wall-clock timestamps."""
    ev = votes.get("market_evidence") if isinstance(votes, dict) and isinstance(votes.get("market_evidence"), dict) else {}
    ev_tk = ev.get("ticker_observation") if isinstance(ev.get("ticker_observation"), dict) else {}
    ev_spy = ev.get("spy_benchmark") if isinstance(ev.get("spy_benchmark"), dict) else {}
    return {
        "price_validity": (
            votes.get("price_validity")
            if "price_validity" in votes
            else (item.get("price_validity") or ev_tk.get("price_validity"))
        ),
        "price_freshness": (
            votes.get("price_freshness")
            if "price_freshness" in votes
            else (item.get("price_freshness") or votes.get("freshness") or item.get("freshness") or ev_tk.get("freshness"))
        ),
        "price_observed_at": (
            votes.get("price_observed_at_utc")
            or item.get("price_observed_at_utc")
            or votes.get("observation_time")
            or item.get("observation_time")
            or ev_tk.get("observation_time_utc")
        ),
        "spy_price_validity": (
            votes.get("spy_price_validity")
            if "spy_price_validity" in votes
            else (item.get("spy_price_validity") or ev_spy.get("price_validity"))
        ),
        "spy_freshness": (
            votes.get("spy_freshness")
            if "spy_freshness" in votes
            else (item.get("spy_freshness") or ev_spy.get("freshness"))
        ),
        "spy_observed_at": (
            votes.get("spy_observed_at_utc")
            or item.get("spy_observed_at_utc")
            or votes.get("benchmark_observed_at_utc")
            or item.get("benchmark_observed_at_utc")
            or ev_spy.get("observation_time_utc")
        ),
    }


def _validate_spot_pair_provenance(
    has_logged_price: bool,
    has_logged_spy_price: bool,
    provenance: Optional[Dict[str, Any]],
    benchmark_start_date: date,
) -> Tuple[bool, str, Optional[float]]:
    """Verify whether a logged (stock, SPY) price pair is provenance-safe for contemporaneous pairing.

    Both sides must satisfy the market-data validity/freshness policy (`VALID` + `CURRENT`/`DELAYED`),
    provide strict aware source observation timestamps on `benchmark_start_date` (NY), and fall
    within `MAX_SPOT_PAIR_SKEW_SECONDS`. Wall-clock logging timestamps are never substituted.
    """
    if not (has_logged_price and has_logged_spy_price):
        return False, "no_spy_spot", None
    prov = provenance if isinstance(provenance, dict) else {}

    stock_val = str(prov.get("price_validity") or "").strip().upper()
    stock_fresh = str(prov.get("price_freshness") or "").strip().upper()
    if stock_val != _VALID_PRICE_VALIDITY or stock_fresh not in _ACTIONABLE_FRESHNESS:
        return False, "unverified_or_stale_stock_spot", None

    spy_val = str(prov.get("spy_price_validity") or "").strip().upper()
    spy_fresh = str(prov.get("spy_freshness") or "").strip().upper()
    if spy_val != _VALID_PRICE_VALIDITY or spy_fresh not in _ACTIONABLE_FRESHNESS:
        return False, "unverified_or_stale_spy_spot", None

    stock_obs_utc = _parse_strict_aware_utc(prov.get("price_observed_at"))
    spy_obs_utc = _parse_strict_aware_utc(prov.get("spy_observed_at"))
    if stock_obs_utc is None or spy_obs_utc is None:
        return False, "missing_observation_timestamp", None

    skew_seconds = abs((stock_obs_utc - spy_obs_utc).total_seconds())
    if skew_seconds > MAX_SPOT_PAIR_SKEW_SECONDS:
        return False, "excessive_timestamp_skew", round(skew_seconds, 1)

    if (
        stock_obs_utc.astimezone(_NY_TZ).date() != benchmark_start_date
        or spy_obs_utc.astimezone(_NY_TZ).date() != benchmark_start_date
    ):
        return False, "observation_date_mismatch", round(skew_seconds, 1)

    return True, "valid_pair", round(skew_seconds, 1)


def _evaluate_entry_window(
    df: Any,
    bar_dates: List[date],
    spy_bars: Optional[Tuple[Any, List[date]]],
    decision_date: date,
    logged_price: Optional[float],
    action: str,
    logged_spy_price: Optional[float] = None,
    round_trip_friction_pct: float = 0.0,
    spot_provenance: Optional[Dict[str, Any]] = None,
    friction_model: Optional[Dict[str, Any]] = None,
    row_notional_eur: Optional[Decimal] = None,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Evaluate one entry's 5-session gross move, net directional estimate, and SPY-aligned performance.

    Returns ("ok", metrics), ("pending", None), or ("skip", None).
    - When both `logged_price` and `logged_spy_price` pass provenance, freshness, and bounded-skew
      verification (`logged_spot_pair`), stock and SPY are measured from their contemporaneous
      decision-time spots to the exact +5 session close.
    - Otherwise (`close_to_close_exact_dates`), relative benchmark performance (`vs_spy_5d_pct`,
      `hit`) pairs stock and SPY daily closes on the exact same `[benchmark_start_date ->
      benchmark_end_date]` window.
    - Gross forward moves (`ret_1d_pct`, `ret_3d_pct`, `ret_5d_pct`, MFE/MAE) start from
      `entry_price` (logged spot when provided, else `anchor_close`).
    """
    has_logged_price = bool(logged_price and logged_price > 0)
    has_logged_spy_price = bool(logged_spy_price and logged_spy_price > 0)
    ge_pos = bisect_left(bar_dates, decision_date)
    if ge_pos < len(bar_dates) and bar_dates[ge_pos] == decision_date:
        anchor_pos = ge_pos
    elif has_logged_price:
        # Decision logged on a weekend/holiday reflects the last completed session close before it.
        if ge_pos == 0:
            return "pending", None
        anchor_pos = ge_pos - 1
    else:
        # Preserve existing behaviour when no entry price was logged: anchor at next trading close.
        if ge_pos >= len(bar_dates):
            return "pending", None
        anchor_pos = ge_pos

    end_pos = anchor_pos + HOLDING_SESSIONS
    if end_pos >= len(bar_dates):
        return "pending_incomplete_window", None

    anchor_close = _adjusted_bar_value(df, anchor_pos, "Close")
    end_close = _adjusted_bar_value(df, end_pos, "Close")
    if not anchor_close or anchor_close <= 0 or not end_close or end_close <= 0:
        return "invalid_price", None

    stock_adj_factor = _bar_adj_ratio(df, anchor_pos)
    if has_logged_price:
        entry_price = float(logged_price) * stock_adj_factor
        if entry_price <= 0 or not math.isfinite(entry_price):
            return "invalid_price", None
        if bar_dates[anchor_pos] == decision_date and _is_price_basis_mismatch(df, anchor_pos, entry_price):
            return "price_basis_mismatch", None
    else:
        entry_price = float(anchor_close)

    benchmark_start_date = bar_dates[anchor_pos]
    benchmark_end_date = bar_dates[end_pos]

    pair_ok, spot_pair_status, spot_pair_skew = _validate_spot_pair_provenance(
        has_logged_price, has_logged_spy_price, spot_provenance, benchmark_start_date
    )

    if pair_ok:
        spy_end_close = _bar_close_on_date(spy_bars, benchmark_end_date)
        if spy_end_close is None:
            return "pending_missing_benchmark", None
        spy_adj_factor = 1.0
        spy_anchor_idx = None
        if spy_bars is not None:
            spy_df, spy_dates = spy_bars
            s_idx = bisect_left(spy_dates, benchmark_start_date)
            if s_idx < len(spy_dates) and spy_dates[s_idx] == benchmark_start_date:
                spy_anchor_idx = s_idx
                spy_adj_factor = _bar_adj_ratio(spy_df, s_idx)
        spy_entry_ref = float(logged_spy_price) * spy_adj_factor
        if (
            spy_bars is not None
            and spy_anchor_idx is not None
            and _is_price_basis_mismatch(spy_bars[0], spy_anchor_idx, spy_entry_ref)
        ):
            pair_ok = False
            spot_pair_status = "spy_price_basis_mismatch"
        else:
            spy_ret_5d = ((spy_end_close - spy_entry_ref) / spy_entry_ref) * 100.0
            benchmark_entry_price = entry_price
            benchmark_alignment = "logged_spot_pair"

    if not pair_ok:
        spy_start_close = _bar_close_on_date(spy_bars, benchmark_start_date)
        spy_end_close = _bar_close_on_date(spy_bars, benchmark_end_date)
        if spy_start_close is None or spy_end_close is None:
            return "pending_missing_benchmark", None
        spy_entry_ref = spy_start_close
        spy_ret_5d = ((spy_end_close - spy_start_close) / spy_start_close) * 100.0
        benchmark_entry_price = float(anchor_close)
        benchmark_alignment = "close_to_close_exact_dates"

    fwd_positions = range(anchor_pos + 1, end_pos + 1)
    closes = [v for v in (_adjusted_bar_value(df, p, "Close") for p in fwd_positions) if v is not None]
    if len(closes) < HOLDING_SESSIONS:
        return "invalid_price", None
    valid_highs = (
        [v for v in (_adjusted_bar_value(df, p, "High") for p in fwd_positions) if v is not None]
        if "High" in df.columns
        else closes
    ) or closes
    valid_lows = (
        [v for v in (_adjusted_bar_value(df, p, "Low") for p in fwd_positions) if v is not None]
        if "Low" in df.columns
        else closes
    ) or closes

    ret_1d_raw = ((closes[0] - entry_price) / entry_price) * 100.0
    ret_1d = round(ret_1d_raw, 2)
    ret_3d = round(((closes[2] - entry_price) / entry_price) * 100.0, 2)
    ret_5d_raw = ((closes[-1] - entry_price) / entry_price) * 100.0
    ret_5d = round(ret_5d_raw, 2)

    # Legacy raw upside/downside excursions (preserved for backward compatibility).
    raw_up_pct = ((max(valid_highs) - entry_price) / entry_price) * 100.0
    raw_dn_pct = ((min(valid_lows) - entry_price) / entry_price) * 100.0
    mfe = round(raw_up_pct, 2)
    mae = round(raw_dn_pct, 2)

    is_defensive = action in DEFENSIVE_ACTIONS
    direction = "DEFENSIVE" if is_defensive else "POSITIVE"
    # Directional excursions: positive = favourable to recommendation, negative = adverse against call.
    if is_defensive:
        directional_mfe = round(-raw_dn_pct, 2)
        directional_mae = round(-raw_up_pct, 2)
    else:
        directional_mfe = mfe
        directional_mae = mae

    benchmark_stock_ret_5d_raw = ((end_close - benchmark_entry_price) / benchmark_entry_price) * 100.0
    benchmark_stock_ret_5d = round(benchmark_stock_ret_5d_raw, 2)
    vs_spy_5d_raw = benchmark_stock_ret_5d_raw - spy_ret_5d
    vs_spy_5d = round(vs_spy_5d_raw, 2)
    directional_vs_spy_5d = round(-vs_spy_5d_raw if is_defensive else vs_spy_5d_raw, 2)
    hit = vs_spy_5d < 0.0 if is_defensive else vs_spy_5d > 0.0

    gross_directional_1d = -ret_1d_raw if is_defensive else ret_1d_raw
    gross_directional_5d = -ret_5d_raw if is_defensive else ret_5d_raw
    applied_friction_pct, min_fee_applied, notional_used = _action_friction_pct(
        action, round_trip_friction_pct, friction_model=friction_model, row_notional_eur=row_notional_eur
    )
    net_directional_5d_raw = gross_directional_5d - applied_friction_pct
    realized_favorable = gross_directional_5d > 0.0
    net_profitable = net_directional_5d_raw > 0.0

    return "ok", {
        "direction": direction,
        "entry_price": round(entry_price, 4),
        "entry_price_source": "logged_price" if has_logged_price else "session_close",
        "price_basis_normalized": bool(has_logged_price and abs(stock_adj_factor - 1.0) > 1e-6),
        "price_adjustment_factor": round(stock_adj_factor, 6),
        "benchmark_alignment": benchmark_alignment,
        "spot_pair_status": spot_pair_status,
        "spot_pair_skew_seconds": spot_pair_skew,
        "benchmark_start_date": benchmark_start_date.isoformat(),
        "benchmark_end_date": benchmark_end_date.isoformat(),
        "benchmark_entry_price": round(benchmark_entry_price, 4),
        "benchmark_spy_entry_price": round(spy_entry_ref, 4),
        "ret_1d_pct": ret_1d,
        "ret_3d_pct": ret_3d,
        "ret_5d_pct": ret_5d,
        "gross_directional_ret_1d_pct": round(gross_directional_1d, 2),
        "gross_directional_ret_5d_pct": round(gross_directional_5d, 2),
        "benchmark_stock_ret_5d_pct": benchmark_stock_ret_5d,
        "spy_ret_5d_pct": round(spy_ret_5d, 2),
        "vs_spy_5d_pct": vs_spy_5d,
        "directional_vs_spy_5d_pct": directional_vs_spy_5d,
        "estimated_friction_pct": round(applied_friction_pct, 2),
        "min_fee_floor_applied": min_fee_applied,
        "notional_eur_used": round(notional_used, 2) if notional_used is not None else None,
        "net_directional_ret_5d_pct": round(net_directional_5d_raw, 2),
        "max_favorable_pct": mfe,
        "max_adverse_pct": mae,
        "directional_mfe_pct": directional_mfe,
        "directional_mae_pct": directional_mae,
        "hit": hit,
        "realized_favorable": realized_favorable,
        "net_profitable": net_profitable,
    }


def _sort_key_utc(raw_date: Any) -> datetime:
    """UTC instant for chronological sorting (avoids PEP 495 same-zone fold equality at DST fall-back)."""
    dt = _parse_entry_datetime_ny(raw_date)
    return dt.astimezone(timezone.utc) if dt is not None else _MIN_UTC_DT


def unscored_record_class(entry: Dict[str, Any]) -> Optional[str]:
    """`watch`, `unresolved` or `negated_buy` for a stored row that is not a scorable call, else None."""
    votes = entry.get("votes") if isinstance(entry.get("votes"), dict) else {}
    action = str(entry.get("action") or entry.get("action_proposed") or "").strip().upper()
    outcome = str(entry.get("decision_outcome") or "").strip().upper()
    record_class = str(votes.get("record_class") or "").strip().upper()
    if "UNRESOLVED" in (action, outcome, record_class):
        return "unresolved"
    if record_class == "NEGATED_BUY":
        return "negated_buy"
    if "WATCH" in (action, record_class):
        return "watch"
    return None


def _split_scorable(entries: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """(entries that may be scored, counts of the rows set aside). Runs before duplicates are removed, so a
    waiting buy cannot displace a real one; conflicts are checked first, so A-1 results do not change."""
    counts = dict.fromkeys(
        ("watch", "unresolved", "negated_buy", "buy_on_trigger", "buy_limit_not_met", "buy_terms_unclear"), 0
    )
    calls: List[Dict[str, Any]] = []
    for e in entries:
        reason = unscored_record_class(e)
        if reason:
            counts[reason] += 1
        else:
            calls.append(e)
    conflicted, _ = _simultaneous_conflicts(calls)
    scorable: List[Dict[str, Any]] = []
    for e in calls:
        votes = e.get("votes") if isinstance(e.get("votes"), dict) else {}
        waiting = waiting_buy_reason(
            _extract_action_from_entry(e), votes.get("price_condition"), votes.get("trigger_state")
        )
        if waiting and id(e) not in conflicted:
            counts[waiting] += 1
        else:
            scorable.append(e)
    return scorable, counts


class _CallChange(NamedTuple):
    """A moment when the Council's call on a ticker changed."""
    at: datetime
    label: str
    rows: List[Dict[str, Any]]  # everything said at that moment
    calls: List[Dict[str, Any]]  # the scorable calls in it; empty for WATCH, waiting buys and the like


def _call_changes(entries: List[Dict[str, Any]]) -> Dict[Tuple[date, str], List[_CallChange]]:
    """Each change of call per New York day and ticker, oldest first, from oldest-first council rows.

    Uses every row with a clock time, before duplicates and unscored rows are removed, because those also end
    the call before them. Rows saved at one instant are one reply; its scorable calls say what the call was.
    A reply that contradicts itself ends the current call only when that call is not one of its actions.
    """
    scorable, _ = _split_scorable(entries)
    scorable_ids = {id(e) for e in scorable}
    conflicted, _ = _simultaneous_conflicts(scorable)
    moments: Dict[Tuple[date, str], Dict[datetime, List[Dict[str, Any]]]] = {}
    for e in entries:
        ticker, at = _extract_ticker_from_entry(e), _parse_entry_datetime_ny(_entry_timestamp(e))
        if ticker and at is not None and _has_clock_time(e):
            moments.setdefault((at.date(), ticker), {}).setdefault(at.astimezone(timezone.utc), []).append(e)
    out: Dict[Tuple[date, str], List[_CallChange]] = {}
    for key, by_time in moments.items():
        changes: List[_CallChange] = []
        for instant, rows in by_time.items():
            calls = [e for e in rows if id(e) in scorable_ids]
            if any(id(e) in conflicted for e in calls):
                if changes and changes[-1].label in {_extract_action_from_entry(e) for e in calls}:
                    continue
                label, calls = "CONFLICTING", []
            elif calls:
                label = "/".join(sorted({_extract_action_from_entry(e) for e in calls}))
            else:
                label = "/".join(sorted({(unscored_record_class(e) or "waiting_buy").upper() for e in rows}))
            if not changes or changes[-1].label != label:
                changes.append(_CallChange(instant.astimezone(_NY_TZ), label, rows, calls))
        out[key] = changes
    return out


def scored_decisions(decision_log: Any, keep_changes: bool = False) -> Tuple[List[Dict[str, Any]], int, int, List[Dict[str, Any]]]:
    """Council recommendations eligible for scoring, oldest first: (entries, total_logged, duplicates_removed, conflicts).

    Includes non-alert Council calls with or without an agreement score (S_A). WATCH, unresolved and
    negated-buy rows and buys that were not immediate are left out (see `_split_scorable`). Alert Sentinel rows are
    excluded and remain isolated in `backtest_alert_log()`. `keep_changes` also keeps calls that return to an earlier action
    (see `dedupe_decision_entries`).
    """
    raw_list = list(decision_log) if isinstance(decision_log, list) else []
    entries = [e for e in _flatten_decision_entries(raw_list) if not _is_alert_decision_entry(e)]
    # Adapters differ in order (SQLite lists newest-first); sort oldest-first by UTC instant.
    entries.sort(key=lambda e: _sort_key_utc(_entry_timestamp(e)))
    change_ids = {
        id(e) for changes in _call_changes(entries).values() for change in changes for e in change.calls
    } if keep_changes else frozenset()
    entries, _ = _split_scorable(entries)
    # Amendment A-1: drop repeats and simultaneous HOLD/TRIM conflicts, so repeats do not inflate the sample.
    kept, duplicates, conflicts = dedupe_decision_entries(entries, change_ids)
    return kept, len(entries), duplicates, conflicts


def decision_key(entry: Dict[str, Any]) -> Tuple[str, str, str]:
    """(ny_date, ticker, action): what identifies a decision once deduped."""
    dt = _parse_entry_datetime_ny(_entry_timestamp(entry))
    return dt.date().isoformat() if dt else "", _extract_ticker_from_entry(entry), _extract_action_from_entry(entry)


def _stock_day_summary(rows: Sequence[Dict[str, Any]], averages: Sequence[str]) -> Dict[str, Any]:
    """Hit rate and averages with the same weight for each ticker and day, however many calls it had."""
    days: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in rows:
        days.setdefault((r["date"], r["ticker"]), []).append(r)

    def _mean(key: str) -> Optional[float]:
        if not days:
            return None
        return sum(sum(float(r[key]) for r in calls) / len(calls) for calls in days.values()) / len(days)

    hit_rate = _mean("hit")
    out: Dict[str, Any] = {
        "call_count": len(rows),
        "stock_day_count": len(days),
        "hit_rate_pct": round(hit_rate * 100.0, 1) if hit_rate is not None else None,
    }
    for key in averages:
        value = _mean(key)
        out[f"avg_{key}"] = round(value, 2) if value is not None else None
    return out


def _untimed_call_reason(entry: Dict[str, Any], action: str, price: float) -> Optional[str]:
    """Why a call did not ask for something at once (so its price is not its start), or None when it did."""
    if action in ("HOLD", "AVOID"):
        return None
    if action not in BUY_SIDE_ACTIONS and action not in SELL_SIDE_ACTIONS:
        return "terms_unclear"
    votes = entry.get("votes") if isinstance(entry.get("votes"), dict) else {}
    condition, state = votes.get("price_condition"), votes.get("trigger_state")
    if condition is None:  # saved before the terms were: read them from the saved bullet
        _, found, body = str(entry.get("transcript_text") or "").partition(_extract_ticker_from_entry(entry))
        if not found:
            return "terms_unclear"
        terms = {"action": action, **_read_price_terms(action, body)}
        condition, state = terms.get("price_condition"), evaluate_price_condition(terms, price)
    if condition == "UNCONDITIONAL":
        return None
    if condition == "LIMIT":
        return None if state == "CONDITION_MET" else "limit_not_met"
    return "conditional" if condition == "CONDITIONAL" else "terms_unclear"


def _usable_call_price(entry: Dict[str, Any], day: date) -> Optional[float]:
    """The saved decision-time price, only when the quote was valid, current and observed that day."""
    price = _safe_float(_logged_price_raw(entry))
    if price is None or price <= 0:
        return None
    prov = _extract_spot_provenance(entry, entry.get("votes") if isinstance(entry.get("votes"), dict) else {})
    observed = _parse_strict_aware_utc(prov["price_observed_at"])
    if (
        str(prov["price_validity"] or "").strip().upper() != _VALID_PRICE_VALIDITY
        or str(prov["price_freshness"] or "").strip().upper() not in _ACTIONABLE_FRESHNESS
        or observed is None
        or observed.astimezone(_NY_TZ).date() != day
    ):
        return None
    return price


def _call_timing(
    changes_by_day: Dict[Tuple[date, str], List[_CallChange]],
    final_bars: Callable[[str], Optional[Tuple[Any, List[date]]]],
    friction_pct: Callable[[Dict[str, Any], str], float],
    limit: int,
) -> Dict[str, Any]:
    """What each call's price did until the Council changed that call, or until the regular close.

    `changes_by_day` comes from `_call_changes`. A call is left out, and counted in `not_scored`, when its
    price or the price that ends it is unknown, or when it waited for a condition.
    Costs apply only to calls that ask for a trade.
    """
    timed = [
        (change.at, ticker, e, changes[i + 1] if i + 1 < len(changes) else None)
        for (_, ticker), changes in changes_by_day.items() for i, change in enumerate(changes) for e in change.calls
    ]
    timed.sort(key=lambda row: (_sort_key_utc(_entry_timestamp(row[2])), row[1]), reverse=True)

    not_scored: Dict[str, int] = dict.fromkeys((
        "no_saved_price", "price_not_current", "conditional", "limit_not_met", "terms_unclear", "after_close",
        "next_price_not_current", "close_not_known", "price_basis_mismatch",
    ), 0)
    rows: List[Dict[str, Any]] = []
    unexamined = 0
    for idx, (at, ticker, e, following) in enumerate(timed):
        if len(rows) >= limit:
            unexamined = len(timed) - idx
            break
        day, action = at.date(), _extract_action_from_entry(e)
        start = _usable_call_price(e, day)
        if start is None:
            not_scored["no_saved_price" if _logged_price_raw(e) is None else "price_not_current"] += 1
            continue
        reason = _untimed_call_reason(e, action, start)
        if reason:
            not_scored[reason] += 1
            continue
        close_at = session_close_et(day)
        if at.time() >= close_at:
            not_scored["after_close"] += 1
            continue
        if following is not None and following.at.time() < close_at:
            end = next((p for p in (_usable_call_price(row, day) for row in following.rows) if p is not None), None)
            ended_by, ended_at = following.label, following.at.strftime("%H:%M")
            if end is None:
                not_scored["next_price_not_current"] += 1
                continue
            move = (end - start) / start * 100.0
        else:
            ended_by, ended_at = "CLOSE", close_at.strftime("%H:%M")
            bars = final_bars(ticker)
            pos = bisect_left(bars[1], day) if bars is not None else 0
            if bars is None or pos >= len(bars[1]) or bars[1][pos] != day:
                not_scored["close_not_known"] += 1
                continue
            adjusted_start = start * _bar_adj_ratio(bars[0], pos)
            adjusted_close = _adjusted_bar_value(bars[0], pos, "Close")
            if not adjusted_close or adjusted_start <= 0:
                not_scored["close_not_known"] += 1
                continue
            if _is_price_basis_mismatch(bars[0], pos, adjusted_start):
                not_scored["price_basis_mismatch"] += 1
                continue
            move = (adjusted_close - adjusted_start) / adjusted_start * 100.0
        directional = -move if action in DEFENSIVE_ACTIONS else move
        is_trade = action in BUY_SIDE_ACTIONS or action in SELL_SIDE_ACTIONS
        net = directional - friction_pct(e, action)
        rows.append({
            "date": day.isoformat(),
            "ticker": ticker,
            "action": action,
            "called_at_et": at.strftime("%H:%M"),
            "ended_at_et": ended_at,
            "ended_by": ended_by,
            "price": round(start, 4),
            "move_pct": round(move, 2),
            "directional_move_pct": round(directional, 2),
            "net_directional_move_pct": round(net, 2),
            "hit": directional > 0.0,
            "covers_costs": net > 0.0 if is_trade else None,
        })
    rows.reverse()
    averages = ("directional_move_pct", "net_directional_move_pct")
    trades = [r for r in rows if r["covers_costs"] is not None]
    return {
        "basis": "price_at_call_until_next_change_of_call_or_regular_close",
        "scored_count": len(rows),
        "hit_rate_pct": round(sum(r["hit"] for r in rows) / len(rows) * 100.0, 1) if rows else None,
        "stock_day_summary": _stock_day_summary(rows, averages),
        "trade_calls": {
            "count": len(trades),
            "covers_costs_count": sum(bool(r["covers_costs"]) for r in trades),
        },
        "by_action": {
            act: _stock_day_summary([r for r in rows if r["action"] == act], averages)
            for act in sorted({r["action"] for r in rows})
        },
        "calls_with_clock_time": len(timed),
        "not_scored": not_scored,
        "unexamined_due_to_limit": unexamined,
        "entries": rows,
    }


def backtest_decision_log(
    decision_log: List[Dict[str, Any]],
    history_provider: Optional[Callable[[str], Any]] = None,
    max_entries: int = 25,
    friction_pct: Optional[float] = None,
    notional_eur: Optional[Any] = None,
) -> Dict[str, Any]:
    """Evaluates Council decision_log recommendations against forward historical OHLCV bars.

    Scores non-alert Council calls independently of `agreement_score_sa`. WATCH, unresolved and negated-buy
    rows and buys that were not immediate are counted in `reconciliation.isolated_not_scored`, not scored.
    S_A is optional metadata used solely for consensus-strength stratification.
    ``pending_count`` is the decisions not scored yet because their five sessions, or SPY's
    exact-date observations for those sessions, are not complete.
    """
    friction_model = _resolve_friction_model(friction_pct, notional_eur=notional_eur)
    default_notional_dec = _parse_positive_decimal(notional_eur) if notional_eur is not None else None
    rt_friction = float(friction_model["us_round_trip_pct"])

    raw_list = list(decision_log) if isinstance(decision_log, list) else []
    session_level_rows_ignored = sum(
        1 for item in raw_list
        if isinstance(item, dict)
        and not item.get("decisions")
        and str(item.get("ticker") or "").strip().upper() in _NON_TICKER_LABELS
    )
    all_flattened = _flatten_decision_entries(raw_list)
    alert_rows_isolated = sum(1 for e in all_flattened if _is_alert_decision_entry(e))
    council_rows = sorted(
        (e for e in all_flattened if not _is_alert_decision_entry(e)),
        key=lambda e: _sort_key_utc(_entry_timestamp(e)),
    )
    council_logged_entries, isolated_not_scored = _split_scorable(council_rows)

    logged_with_valid_sa = 0
    logged_missing_sa = 0
    logged_invalid_sa = 0
    logged_evidence_counts = {"complete": 0, "partial": 0, "unavailable": 0}
    logged_unavailable_before_capture = 0
    for e in council_logged_entries:
        _, sa_st = _entry_agreement_score_with_status(e)
        if sa_st == "VALID":
            logged_with_valid_sa += 1
        elif sa_st == "INVALID":
            logged_invalid_sa += 1
        else:
            logged_missing_sa += 1
        ev_st = classify_market_evidence_coverage(e, e.get("votes") if isinstance(e.get("votes"), dict) else None)
        logged_evidence_counts[ev_st.lower()] += 1
        if ev_st == "UNAVAILABLE" and _predates_market_evidence_capture(e):
            logged_unavailable_before_capture += 1

    entries_list, total_logged, duplicates_removed, conflicting_sessions = scored_decisions(raw_list, keep_changes=True)
    # Calls that return to an action already given that day (the second SELL of SELL, BUY, SELL).
    seen_keys: set = set()
    returning_calls: set = set()
    for e in entries_list:
        key = decision_key(e)
        if key in seen_keys:
            returning_calls.add(id(e))
        seen_keys.add(key)
    provider = history_provider or _default_history_provider

    bars_by_symbol: Dict[str, Optional[Tuple[Any, List[date]]]] = {}

    def final_bars(symbol: str) -> Optional[Tuple[Any, List[date]]]:
        if symbol not in bars_by_symbol:
            bars_by_symbol[symbol] = _final_bars(provider(symbol))
        return bars_by_symbol[symbol]

    def _row_notional(entry: Dict[str, Any]) -> Optional[Decimal]:
        entry_votes = entry.get("votes") if isinstance(entry.get("votes"), dict) else {}
        raw = entry_votes.get("notional_eur") if "notional_eur" in entry_votes else entry.get("notional_eur")
        return _parse_positive_decimal(raw) or default_notional_dec

    evaluated: List[Dict[str, Any]] = []
    by_action: Dict[str, Dict[str, Any]] = {}
    by_regime: Dict[str, Dict[str, Any]] = {}
    sa_buckets: Dict[str, Dict[str, Any]] = {
        b: {"count": 0, "hits": 0, "sum_dir_vs_spy_pct": 0.0, "sum_net_dir_pct": 0.0, "entries": []}
        for b in ("<0.60", "0.60-0.79", ">=0.80")
    }
    evaluated_with_valid_sa = 0
    evaluated_missing_sa = 0
    evaluated_invalid_sa = 0
    evaluated_evidence_counts = {"complete": 0, "partial": 0, "unavailable": 0}
    evaluated_unavailable_before_capture = 0
    pending = 0
    pending_incomplete_window = 0
    pending_missing_benchmark = 0
    excluded_missing_ticker = 0
    excluded_invalid_timestamp = 0
    excluded_missing_history = 0
    excluded_invalid_price = 0
    excluded_price_basis_mismatch = 0
    unexamined_due_to_limit = 0
    limit = max(1, int(max_entries or 25))
    spy_bars_checked = False

    # Newest first, so decisions still waiting for their sessions do not use up the limit.
    ordered_newest_first = list(reversed(entries_list))
    for idx, item in enumerate(ordered_newest_first):
        if len(evaluated) >= limit:
            unexamined_due_to_limit = len(ordered_newest_first) - idx
            break
        ticker = _extract_ticker_from_entry(item)
        if not ticker:
            excluded_missing_ticker += 1
            continue
        target_dt = _parse_entry_datetime_ny(_entry_timestamp(item))
        if target_dt is None:
            excluded_invalid_timestamp += 1
            continue
        bars = final_bars(ticker)
        if bars is None:
            excluded_missing_history += 1
            continue
        df, bar_dates = bars
        decision_date = target_dt.date()

        votes = item.get("votes") if isinstance(item.get("votes"), dict) else {}
        explicit_price_raw = _logged_price_raw(item)
        if explicit_price_raw is not None:
            logged_price = _safe_float(explicit_price_raw)
            if logged_price is None or logged_price <= 0:
                excluded_invalid_price += 1
                continue
        else:
            logged_price = None

        logged_spy_price = _safe_float(
            item.get("spy_price") or item.get("benchmark_price") or votes.get("spy_price") or votes.get("benchmark_price")
        )
        row_notional = _row_notional(item)
        action = _extract_action_from_entry(item)
        spy_bars_checked = True
        status, metrics = _evaluate_entry_window(
            df,
            bar_dates,
            final_bars(BENCHMARK_TICKER),
            decision_date,
            logged_price,
            action,
            logged_spy_price=logged_spy_price,
            round_trip_friction_pct=rt_friction,
            spot_provenance=_extract_spot_provenance(item, votes),
            friction_model=friction_model,
            row_notional_eur=row_notional,
        )
        if status in ("pending", "pending_incomplete_window", "pending_missing_benchmark"):
            pending += 1
            if status == "pending_missing_benchmark":
                pending_missing_benchmark += 1
            else:
                pending_incomplete_window += 1
            continue
        if status == "price_basis_mismatch":
            excluded_price_basis_mismatch += 1
            continue
        if status != "ok" or metrics is None:
            excluded_invalid_price += 1
            continue

        regime = _extract_entry_regime(item, votes)
        raw_sa, sa_status = _entry_agreement_score_with_status(item)
        sa_score = round(raw_sa, 4) if raw_sa is not None else None
        ev_status = classify_market_evidence_coverage(item, votes)
        evaluated_evidence_counts[ev_status.lower()] += 1
        if ev_status == "UNAVAILABLE" and _predates_market_evidence_capture(item):
            evaluated_unavailable_before_capture += 1

        if sa_status == "VALID":
            evaluated_with_valid_sa += 1
        elif sa_status == "INVALID":
            evaluated_invalid_sa += 1
        else:
            evaluated_missing_sa += 1

        row_res = {
            "date": target_dt.date().isoformat() if target_dt is not None else str(item.get("date") or ""),
            "ticker": ticker,
            "action": action,
            "regime": regime,
            "agreement_score_sa": sa_score,
            "agreement_score_status": sa_status,
            "market_evidence_status": ev_status,
            "called_at_et": target_dt.strftime("%H:%M") if _has_clock_time(item) else None,
            "returns_to_earlier_call": id(item) in returning_calls,
            **metrics,
        }
        evaluated.append(row_res)

        bucket = by_action.setdefault(
            action,
            {
                "direction": metrics["direction"],
                "count": 0,
                "hits": 0,
                "sum_5d_pct": 0.0,
                "sum_gross_dir_5d_pct": 0.0,
                "sum_net_5d_pct": 0.0,
                "sum_vs_spy_pct": 0.0,
                "sum_dir_vs_spy_pct": 0.0,
                "sum_mae_pct": 0.0,
                "sum_dir_mfe_pct": 0.0,
                "sum_dir_mae_pct": 0.0,
                "entries": [],
            },
        )
        bucket["count"] += 1
        bucket["entries"].append(row_res)
        if metrics["hit"]:
            bucket["hits"] += 1
        bucket["sum_5d_pct"] += metrics["ret_5d_pct"]
        bucket["sum_gross_dir_5d_pct"] += metrics["gross_directional_ret_5d_pct"]
        bucket["sum_net_5d_pct"] += metrics["net_directional_ret_5d_pct"]
        bucket["sum_vs_spy_pct"] += metrics["vs_spy_5d_pct"]
        bucket["sum_dir_vs_spy_pct"] += metrics["directional_vs_spy_5d_pct"]
        bucket["sum_mae_pct"] += metrics["max_adverse_pct"]
        bucket["sum_dir_mfe_pct"] += metrics["directional_mfe_pct"]
        bucket["sum_dir_mae_pct"] += metrics["directional_mae_pct"]

        rb = by_regime.setdefault(
            regime,
            {"count": 0, "hits": 0, "sum_gross_dir_5d_pct": 0.0, "sum_net_5d_pct": 0.0, "sum_dir_vs_spy_pct": 0.0, "entries": []},
        )
        rb["count"] += 1
        rb["entries"].append(row_res)
        if metrics["hit"]:
            rb["hits"] += 1
        rb["sum_gross_dir_5d_pct"] += metrics["gross_directional_ret_5d_pct"]
        rb["sum_net_5d_pct"] += metrics["net_directional_ret_5d_pct"]
        rb["sum_dir_vs_spy_pct"] += metrics["directional_vs_spy_5d_pct"]

        sa_key = _agreement_score_bucket(sa_score)
        if sa_key is not None:
            sb = sa_buckets[sa_key]
            sb["count"] += 1
            sb["entries"].append(row_res)
            if metrics["hit"]:
                sb["hits"] += 1
            sb["sum_dir_vs_spy_pct"] += metrics["directional_vs_spy_5d_pct"]
            sb["sum_net_dir_pct"] += metrics["net_directional_ret_5d_pct"]

    evaluated.reverse()  # back to oldest first
    n = len(evaluated)

    def _subgroup_uncertainty(entries_sub: List[Dict[str, Any]]) -> Dict[str, Any]:
        st = _effective_independent_stats(entries_sub, by_stock_day=True)
        return {
            "effective_independent_count": st["effective_independent_count"],
            "overlapping_window_clusters": st["overlapping_window_clusters"],
            "ci_method": st["ci_method"],
            "hit_rate_ci95_pct": st["hit_rate_ci95_pct"],
            "hit_rate_ci95_spans_50": st["hit_rate_ci95_spans_50"],
            "hit_rate_ci95_unavailable_reason": st["hit_rate_ci95_unavailable_reason"],
        }

    stock_day_averages = ("net_directional_ret_5d_pct", "directional_vs_spy_5d_pct")
    by_action_summary = {
        act: {
            "direction": b["direction"],
            "action_class": recommendation_class(act),
            "count": b["count"],
            "hit_rate_pct": round((b["hits"] / b["count"]) * 100.0, 1),
            "stock_day_summary": _stock_day_summary(b["entries"], stock_day_averages),
            **_subgroup_uncertainty(b["entries"]),
            "avg_ret_5d_pct": round(b["sum_5d_pct"] / b["count"], 2),
            "avg_gross_directional_ret_5d_pct": round(b["sum_gross_dir_5d_pct"] / b["count"], 2),
            "avg_net_directional_ret_5d_pct": round(b["sum_net_5d_pct"] / b["count"], 2),
            "avg_vs_spy_5d_pct": round(b["sum_vs_spy_pct"] / b["count"], 2),
            "avg_directional_vs_spy_5d_pct": round(b["sum_dir_vs_spy_pct"] / b["count"], 2),
            "avg_mae_pct": round(b["sum_mae_pct"] / b["count"], 2),
            "avg_directional_mfe_pct": round(b["sum_dir_mfe_pct"] / b["count"], 2),
            "avg_directional_mae_pct": round(b["sum_dir_mae_pct"] / b["count"], 2),
        }
        for act, b in by_action.items()
    }
    by_regime_summary = {
        reg: {
            "count": b["count"],
            "hit_rate_pct": round((b["hits"] / b["count"]) * 100.0, 1),
            "stock_day_summary": _stock_day_summary(b["entries"], stock_day_averages),
            **_subgroup_uncertainty(b["entries"]),
            "avg_gross_directional_ret_5d_pct": round(b["sum_gross_dir_5d_pct"] / b["count"], 2),
            "avg_net_directional_ret_5d_pct": round(b["sum_net_5d_pct"] / b["count"], 2),
            "avg_directional_vs_spy_5d_pct": round(b["sum_dir_vs_spy_pct"] / b["count"], 2),
        }
        for reg, b in by_regime.items()
    }
    agreement_outcome_stratification = {
        "metric_meaning": "consensus_strength_not_probability_of_success",
        "interpretation_note": (
            "S_A measures inter-agent Council consensus strength (0..1), NOT a calibrated probability "
            "of success. Recommendations without a valid S_A remain scored in overall metrics and "
            "are excluded only from this consensus-strength stratification."
        ),
        "stratified_count": evaluated_with_valid_sa,
        "excluded_missing_sa_count": evaluated_missing_sa,
        "excluded_invalid_sa_count": evaluated_invalid_sa,
        "buckets": {
            bk: {
                "count": b["count"],
                "hit_rate_pct": round((b["hits"] / b["count"]) * 100.0, 1) if b["count"] else None,
                "stock_day_summary": _stock_day_summary(b["entries"], stock_day_averages),
                **_subgroup_uncertainty(b["entries"]),
                "avg_directional_vs_spy_5d_pct": round(b["sum_dir_vs_spy_pct"] / b["count"], 2) if b["count"] else None,
                "avg_net_directional_ret_5d_pct": round(b["sum_net_dir_pct"] / b["count"], 2) if b["count"] else None,
            }
            for bk, b in sa_buckets.items()
        },
    }

    conflicting_rows_excluded = sum(int(c.get("row_count") or 0) for c in conflicting_sessions)
    eligible_after_dedupe = len(entries_list)
    excluded_total = (
        excluded_missing_ticker
        + excluded_invalid_timestamp
        + excluded_missing_history
        + excluded_invalid_price
        + excluded_price_basis_mismatch
    )
    reconciliation = {
        "total_raw_log_rows": len(raw_list),
        "session_level_rows_ignored": session_level_rows_ignored,
        "alert_rows_isolated": alert_rows_isolated,
        "isolated_not_scored": isolated_not_scored,
        "total_parsed_recommendations": total_logged,
        "total_logged": total_logged,
        "logged_with_valid_sa": logged_with_valid_sa,
        "logged_missing_sa": logged_missing_sa,
        "logged_invalid_sa": logged_invalid_sa,
        "logged_without_valid_sa": logged_missing_sa + logged_invalid_sa,
        "duplicates_removed": duplicates_removed,
        "conflicting_sessions_excluded": len(conflicting_sessions),
        "conflicting_rows_excluded": conflicting_rows_excluded,
        "eligible_after_dedupe": eligible_after_dedupe,
        "evaluated_count": n,
        "evaluated_with_valid_sa": evaluated_with_valid_sa,
        "evaluated_missing_sa": evaluated_missing_sa,
        "evaluated_invalid_sa": evaluated_invalid_sa,
        "evaluated_without_valid_sa": evaluated_missing_sa + evaluated_invalid_sa,
        "pending_count": pending,
        "pending_incomplete_window": pending_incomplete_window,
        "pending_missing_benchmark": pending_missing_benchmark,
        "excluded_total": excluded_total,
        "excluded_missing_ticker": excluded_missing_ticker,
        "excluded_invalid_timestamp": excluded_invalid_timestamp,
        "excluded_missing_history": excluded_missing_history,
        "excluded_invalid_price": excluded_invalid_price,
        "excluded_price_basis_mismatch": excluded_price_basis_mismatch,
        "unexamined_due_to_limit": unexamined_due_to_limit,
        "evaluation_limit": limit,
        "fully_examined": unexamined_due_to_limit == 0,
        "benchmark_history_available": (bars_by_symbol.get(BENCHMARK_TICKER) is not None) if spy_bars_checked else None,
        "reconciled": (
            total_logged == duplicates_removed + conflicting_rows_excluded + eligible_after_dedupe
            and total_logged == logged_with_valid_sa + logged_missing_sa + logged_invalid_sa
            and eligible_after_dedupe == n + pending + excluded_total + unexamined_due_to_limit
            and n == evaluated_with_valid_sa + evaluated_missing_sa + evaluated_invalid_sa
        ),
    }

    evidence_coverage = {
        "logged_recommendations": total_logged,
        "evaluated_recommendations": n,
        "pending_recommendations": pending,
        "excluded_recommendations": excluded_total,
        "unexamined_due_to_limit": unexamined_due_to_limit,
        "is_subset_of_logged": n < total_logged,
        "logged_missing_sa": logged_missing_sa,
        "logged_invalid_sa": logged_invalid_sa,
        "logged_without_valid_sa": logged_missing_sa + logged_invalid_sa,
        "evaluated_with_valid_sa": evaluated_with_valid_sa,
        "evaluated_missing_sa": evaluated_missing_sa,
        "evaluated_invalid_sa": evaluated_invalid_sa,
        "evaluated_without_valid_sa": evaluated_missing_sa + evaluated_invalid_sa,
        "agreement_stratification_sample_size": evaluated_with_valid_sa,
        "market_context_snapshots": {
            "logged": dict(logged_evidence_counts),
            "evaluated": dict(evaluated_evidence_counts),
            "capture_started_on": MARKET_EVIDENCE_CAPTURE_START.isoformat(),
            "unavailable_before_capture": {
                "logged": logged_unavailable_before_capture,
                "evaluated": evaluated_unavailable_before_capture,
            },
        },
    }

    return {
        "total_logged": total_logged,
        "duplicates_removed": duplicates_removed,
        "conflicting_sessions": conflicting_sessions,
        "conflicts_excluded": sum(1 for _ in conflicting_sessions),
        "evaluated_count": n,
        "pending_count": pending,
        "excluded_count": excluded_total,
        "unexamined_due_to_limit": unexamined_due_to_limit,
        "eval_date_start": min(e["date"] for e in evaluated) if n else None,
        "eval_date_end": max(e["date"] for e in evaluated) if n else None,
        "hit_rate_pct": round((sum(1 for e in evaluated if e["hit"]) / n) * 100.0, 1) if n else None,
        "net_profitable_rate_pct": round((sum(1 for e in evaluated if e["net_profitable"]) / n) * 100.0, 1) if n else None,
        "avg_ret_1d_pct": round(sum(e["ret_1d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_ret_5d_pct": round(sum(e["ret_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_gross_directional_ret_1d_pct": round(sum(e["gross_directional_ret_1d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_gross_directional_ret_5d_pct": round(sum(e["gross_directional_ret_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_net_directional_ret_5d_pct": round(sum(e["net_directional_ret_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_benchmark_stock_ret_5d_pct": round(sum(e["benchmark_stock_ret_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_vs_spy_5d_pct": round(sum(e["vs_spy_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_directional_vs_spy_5d_pct": round(sum(e["directional_vs_spy_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_mae_pct": round(sum(e["max_adverse_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_directional_mfe_pct": round(sum(e["directional_mfe_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_directional_mae_pct": round(sum(e["directional_mae_pct"] for e in evaluated) / n, 2) if n else None,
        "stock_day_summary": _stock_day_summary(evaluated, stock_day_averages),
        "call_timing": _call_timing(
            _call_changes(council_rows),
            final_bars,
            lambda e, act: _action_friction_pct(
                act, rt_friction, friction_model=friction_model, row_notional_eur=_row_notional(e)
            )[0],
            limit,
        ),
        "statistical_summary": _effective_independent_stats(evaluated, by_stock_day=True),
        "return_distribution": _return_distribution_summary(evaluated),
        "reconciliation": reconciliation,
        "evidence_coverage": evidence_coverage,
        "friction_model": friction_model,
        "evaluation_methodology": dict(_EVALUATION_METHODOLOGY),
        "by_action": by_action_summary,
        "by_regime": by_regime_summary,
        "agreement_score_outcome_stratification": agreement_outcome_stratification,
        "entries": evaluated,
    }


_ALERT_DEFENSIVE_LABEL_RE = re.compile(
    r"\b(trim|sell|stop|exit|reduce|t1|t2|t3|target|peak|ceiling|profit|breakdown|breach|below|bear|risk|sweep|ssr)\b",
    re.IGNORECASE,
)


# Labels the sentinel gives its watchlist buy-zone rules. It can relabel a Council rule for the same level.
_ENTRY_ALERT_LABEL_RE = re.compile(r"Entry: (?:VWAP Reclaim|VWAP Pullback|Daily Demand OB \([^()]{1,40}\)|Fib Breakout|HOD Breakout)")


def infer_alert_action(event: Dict[str, Any]) -> str:
    """Maps a fired AlertMonitor event to a directional action for forward-return scoring.

    The recommendation that armed the level decides when it is known, then the sentinel's own "Entry:" label
    (a dip into a buy zone is a buy signal although price falls), then the label, message and operator.
    """
    source = str(event.get("source") or "").strip().lower()
    label = str(event.get("label") or "")
    armed_for = str(event.get("recommended_action") or "").strip().upper()
    if armed_for in BUY_SIDE_ACTIONS:
        return "BUY"
    if armed_for in SELL_SIDE_ACTIONS:
        return "TRIM"
    if source in ("sentinel", "council") and _ENTRY_ALERT_LABEL_RE.fullmatch(label):
        return "BUY"
    msg = str(event.get("message") or "")
    op = str(event.get("op") or "").strip().lower()
    direction = str(event.get("direction") or "").strip().lower()

    if direction == "bearish":
        return "TRIM"
    if direction == "bullish":
        return "BUY"
    if source == "analytics":
        if re.search(r"\b(buy|add)\b", label, re.IGNORECASE):
            return "BUY"
        return "TRIM"
    if _ALERT_DEFENSIVE_LABEL_RE.search(label) or _ALERT_DEFENSIVE_LABEL_RE.search(msg):
        return "TRIM"
    if op in ("<=", "crosses_below"):
        return "TRIM"
    if op in (">=", "crosses_above"):
        return "BUY"
    return "HOLD"


def _is_alert_decision_entry(entry: Dict[str, Any]) -> bool:
    if not isinstance(entry, dict):
        return False
    votes = entry.get("votes") if isinstance(entry.get("votes"), dict) else {}
    if str(votes.get("source") or "").strip().lower() == "alert_sentinel":
        return True
    return str(entry.get("decision_outcome") or entry.get("outcome") or "").strip().upper() == "ALERT_FIRED"


def _alert_rule_group_key(entry: Dict[str, Any]) -> str:
    votes = entry.get("votes") if isinstance(entry.get("votes"), dict) else {}
    rule_id = str(votes.get("rule_id") or "").strip()
    alert_source = str(votes.get("alert_source") or "alert").strip().lower()
    if rule_id.startswith("mandate:"):
        return rule_id
    if alert_source == "news_monitor":
        cat = str(votes.get("news_category") or votes.get("op") or "general").strip().lower()
        return f"news_monitor:{cat}"
    if alert_source == "sector_rotation":
        sig = str(votes.get("rotation_signal") or "").strip().lower()
        if sig not in ROTATION_SIGNAL_BUCKETS:
            if ":held_outflow:" in rule_id:
                sig = "held_outflow"
            elif ":inflow:" in rule_id or ":early_inflow:" in rule_id:
                sig = "early_inflow"
            elif ":defensive_shift" in rule_id:
                sig = "defensive_shift"
            else:
                sig = "general"
        return f"sector_rotation:{sig}"
    metric = str(votes.get("metric") or "price").strip().lower()
    op = str(votes.get("op") or "").strip().lower()
    key = f"{alert_source}:{metric} {op}".strip()
    if op in ("<=", "crosses_below") and _extract_action_from_entry(entry) == "BUY":
        return f"{key} entry"  # a dip-buy alert must not share a bucket with stop alerts
    return key


def backtest_alert_log(
    decision_log: List[Dict[str, Any]],
    history_provider: Optional[Callable[[str], Any]] = None,
    max_entries: int = 50,
    friction_pct: Optional[float] = None,
    notional_eur: Optional[Any] = None,
) -> Dict[str, Any]:
    """Evaluates logged Alert Sentinel events against forward OHLCV bars to measure false-alarm rates.

    Explicitly isolated from Council `backtest_decision_log()` via `source="alert_sentinel"` /
    `decision_outcome="ALERT_FIRED"`. Deduplicates by (date, ticker, rule_group) so repeated
    intraday firings do not inflate counts.
    """
    friction_model = _resolve_friction_model(friction_pct, notional_eur=notional_eur)
    default_notional_dec = _parse_positive_decimal(notional_eur) if notional_eur is not None else None
    rt_friction = float(friction_model["us_round_trip_pct"])
    raw_list = list(decision_log) if isinstance(decision_log, list) else []
    alert_entries = [e for e in _flatten_decision_entries(raw_list) if _is_alert_decision_entry(e)]
    alert_entries.sort(key=lambda e: _sort_key_utc(_entry_timestamp(e)))

    kept: List[Dict[str, Any]] = []
    seen: set = set()
    duplicates_removed = 0
    excluded_missing_ticker = 0
    for e in alert_entries:
        ticker = _extract_ticker_from_entry(e)
        if not ticker:
            excluded_missing_ticker += 1
            continue
        dt = _parse_entry_datetime_ny(_entry_timestamp(e))
        rule_key = _alert_rule_group_key(e)
        dedupe_key = (dt.date().isoformat() if dt else "", ticker, rule_key)
        if dedupe_key in seen:
            duplicates_removed += 1
            continue
        seen.add(dedupe_key)
        kept.append(e)

    provider = history_provider or _default_history_provider
    bars_by_symbol: Dict[str, Optional[Tuple[Any, List[date]]]] = {}

    def final_bars(symbol: str) -> Optional[Tuple[Any, List[date]]]:
        if symbol not in bars_by_symbol:
            bars_by_symbol[symbol] = _final_bars(provider(symbol))
        return bars_by_symbol[symbol]

    evaluated: List[Dict[str, Any]] = []
    by_rule: Dict[str, Dict[str, Any]] = {}
    pending = 0
    pending_incomplete_window = 0
    pending_missing_benchmark = 0
    excluded_invalid_timestamp = 0
    excluded_missing_history = 0
    excluded_invalid_price = 0
    excluded_price_basis_mismatch = 0
    unexamined_due_to_limit = 0
    spy_bars_checked = False
    limit = max(1, int(max_entries or 50))

    ordered_kept = list(reversed(kept))
    for idx, item in enumerate(ordered_kept):
        if len(evaluated) >= limit:
            unexamined_due_to_limit = len(ordered_kept) - idx
            break
        ticker = _extract_ticker_from_entry(item)
        if not ticker:
            excluded_missing_ticker += 1
            continue
        target_dt = _parse_entry_datetime_ny(_entry_timestamp(item))
        if target_dt is None:
            excluded_invalid_timestamp += 1
            continue
        bars = final_bars(ticker)
        if bars is None:
            excluded_missing_history += 1
            continue
        df, bar_dates = bars
        decision_date = target_dt.date()

        votes = item.get("votes") if isinstance(item.get("votes"), dict) else {}
        is_rot_alert = str(votes.get("alert_source") or "").strip().lower() == "sector_rotation"
        if is_rot_alert:
            logged_price = None
        else:
            raw_price_candidates = (item.get("price"), item.get("entry_price"), votes.get("price"))
            explicit_price_raw = next((v for v in raw_price_candidates if v is not None and v != ""), None)
            if explicit_price_raw is not None:
                logged_price = _safe_float(explicit_price_raw)
                if logged_price is None or logged_price <= 0:
                    excluded_invalid_price += 1
                    continue
            else:
                logged_price = None
        logged_spy_price = None if is_rot_alert else _safe_float(
            item.get("spy_price") or item.get("benchmark_price") or votes.get("spy_price") or votes.get("benchmark_price")
        )
        row_notional = _parse_positive_decimal(
            votes.get("notional_eur") if "notional_eur" in votes else item.get("notional_eur")
        ) or default_notional_dec
        action = _extract_action_from_entry(item)
        spy_bars_checked = True
        status, metrics = _evaluate_entry_window(
            df,
            bar_dates,
            final_bars(BENCHMARK_TICKER),
            decision_date,
            logged_price,
            action,
            logged_spy_price=logged_spy_price,
            round_trip_friction_pct=rt_friction,
            spot_provenance=_extract_spot_provenance(item, votes),
            friction_model=friction_model,
            row_notional_eur=row_notional,
        )
        if status in ("pending", "pending_incomplete_window", "pending_missing_benchmark"):
            pending += 1
            if status == "pending_missing_benchmark":
                pending_missing_benchmark += 1
            else:
                pending_incomplete_window += 1
            continue
        if status == "price_basis_mismatch":
            excluded_price_basis_mismatch += 1
            continue
        if status != "ok" or metrics is None:
            excluded_invalid_price += 1
            continue

        rule_key = _alert_rule_group_key(item)
        entry_out: Dict[str, Any] = {
            "date": target_dt.date().isoformat() if target_dt is not None else str(item.get("date") or ""),
            "ticker": ticker,
            "rule": rule_key,
            "label": str(votes.get("label") or rule_key),
            "severity": str(votes.get("severity") or "info"),
            "action": action,
            **metrics,
            "false_alarm": not metrics["hit"],
        }
        if isinstance(votes.get("rotation_snapshot"), dict):
            entry_out["rotation_snapshot"] = dict(votes["rotation_snapshot"])
        evaluated.append(entry_out)

        b = by_rule.setdefault(
            rule_key,
            {
                "count": 0,
                "hits": 0,
                "false_alarms": 0,
                "sum_1d_pct": 0.0,
                "sum_5d_pct": 0.0,
                "sum_gross_dir_5d_pct": 0.0,
                "sum_net_5d_pct": 0.0,
                "sum_vs_spy_pct": 0.0,
                "sum_dir_vs_spy_pct": 0.0,
                "sum_mae_pct": 0.0,
                "sum_mfe_pct": 0.0,
                "sum_dir_mae_pct": 0.0,
                "sum_dir_mfe_pct": 0.0,
            },
        )
        b["count"] += 1
        if metrics["hit"]:
            b["hits"] += 1
        else:
            b["false_alarms"] += 1
        b["sum_1d_pct"] += metrics["ret_1d_pct"]
        b["sum_5d_pct"] += metrics["ret_5d_pct"]
        b["sum_gross_dir_5d_pct"] += metrics["gross_directional_ret_5d_pct"]
        b["sum_net_5d_pct"] += metrics["net_directional_ret_5d_pct"]
        b["sum_vs_spy_pct"] += metrics["vs_spy_5d_pct"]
        b["sum_dir_vs_spy_pct"] += metrics["directional_vs_spy_5d_pct"]
        b["sum_mae_pct"] += metrics["max_adverse_pct"]
        b["sum_mfe_pct"] += metrics["max_favorable_pct"]
        b["sum_dir_mae_pct"] += metrics["directional_mae_pct"]
        b["sum_dir_mfe_pct"] += metrics["directional_mfe_pct"]

    evaluated.reverse()
    n = len(evaluated)
    by_rule_items = [
        (
            rk,
            {
                "count": b["count"],
                "hits": b["hits"],
                "false_alarms": b["false_alarms"],
                "hit_rate_pct": round((b["hits"] / b["count"]) * 100.0, 1),
                "false_alarm_rate_pct": round((b["false_alarms"] / b["count"]) * 100.0, 1),
                "avg_ret_1d_pct": round(b["sum_1d_pct"] / b["count"], 2),
                "avg_ret_5d_pct": round(b["sum_5d_pct"] / b["count"], 2),
                "avg_gross_directional_ret_5d_pct": round(b["sum_gross_dir_5d_pct"] / b["count"], 2),
                "avg_net_directional_ret_5d_pct": round(b["sum_net_5d_pct"] / b["count"], 2),
                "avg_vs_spy_5d_pct": round(b["sum_vs_spy_pct"] / b["count"], 2),
                "avg_directional_vs_spy_5d_pct": round(b["sum_dir_vs_spy_pct"] / b["count"], 2),
                "avg_mae_pct": round(b["sum_mae_pct"] / b["count"], 2),
                "avg_mfe_pct": round(b["sum_mfe_pct"] / b["count"], 2),
                "avg_directional_mae_pct": round(b["sum_dir_mae_pct"] / b["count"], 2),
                "avg_directional_mfe_pct": round(b["sum_dir_mfe_pct"] / b["count"], 2),
            },
        )
        for rk, b in by_rule.items()
    ]
    by_rule_items.sort(key=lambda kv: (-kv[1]["false_alarm_rate_pct"], -kv[1]["count"], kv[0]))
    hit_rate = round((sum(1 for e in evaluated if e["hit"]) / n) * 100.0, 1) if n else None
    excluded_total = (
        excluded_missing_ticker
        + excluded_invalid_timestamp
        + excluded_missing_history
        + excluded_invalid_price
        + excluded_price_basis_mismatch
    )
    alert_reconciliation = {
        "total_logged": len(alert_entries),
        "duplicates_removed": duplicates_removed,
        "eligible_after_dedupe": len(kept),
        "evaluated_count": n,
        "pending_count": pending,
        "pending_incomplete_window": pending_incomplete_window,
        "pending_missing_benchmark": pending_missing_benchmark,
        "excluded_total": excluded_total,
        "excluded_missing_ticker": excluded_missing_ticker,
        "excluded_invalid_timestamp": excluded_invalid_timestamp,
        "excluded_missing_history": excluded_missing_history,
        "excluded_invalid_price": excluded_invalid_price,
        "excluded_price_basis_mismatch": excluded_price_basis_mismatch,
        "unexamined_due_to_limit": unexamined_due_to_limit,
        "evaluation_limit": limit,
        "fully_examined": unexamined_due_to_limit == 0,
        "benchmark_history_available": (bars_by_symbol.get(BENCHMARK_TICKER) is not None) if spy_bars_checked else None,
        "reconciled": (
            len(alert_entries) == duplicates_removed + excluded_missing_ticker + len(kept)
            and len(kept) == n + pending + (excluded_total - excluded_missing_ticker) + unexamined_due_to_limit
        ),
    }

    return {
        "total_logged": len(alert_entries),
        "duplicates_removed": duplicates_removed,
        "evaluated_count": n,
        "pending_count": pending,
        "excluded_count": excluded_total,
        "unexamined_due_to_limit": unexamined_due_to_limit,
        "eval_date_start": min(e["date"] for e in evaluated) if n else None,
        "eval_date_end": max(e["date"] for e in evaluated) if n else None,
        "hit_rate_pct": hit_rate,
        "false_alarm_rate_pct": round(100.0 - hit_rate, 1) if hit_rate is not None else None,
        "net_profitable_rate_pct": round((sum(1 for e in evaluated if e["net_profitable"]) / n) * 100.0, 1) if n else None,
        "avg_ret_1d_pct": round(sum(e["ret_1d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_ret_5d_pct": round(sum(e["ret_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_gross_directional_ret_1d_pct": round(sum(e["gross_directional_ret_1d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_gross_directional_ret_5d_pct": round(sum(e["gross_directional_ret_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_net_directional_ret_5d_pct": round(sum(e["net_directional_ret_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_benchmark_stock_ret_5d_pct": round(sum(e["benchmark_stock_ret_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_vs_spy_5d_pct": round(sum(e["vs_spy_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_directional_vs_spy_5d_pct": round(sum(e["directional_vs_spy_5d_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_mae_pct": round(sum(e["max_adverse_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_mfe_pct": round(sum(e["max_favorable_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_directional_mfe_pct": round(sum(e["directional_mfe_pct"] for e in evaluated) / n, 2) if n else None,
        "avg_directional_mae_pct": round(sum(e["directional_mae_pct"] for e in evaluated) / n, 2) if n else None,
        "statistical_summary": _effective_independent_stats(evaluated),
        "return_distribution": _return_distribution_summary(evaluated),
        "reconciliation": alert_reconciliation,
        "friction_model": friction_model,
        "evaluation_methodology": dict(_EVALUATION_METHODOLOGY),
        "by_rule": dict(by_rule_items),
        "entries": evaluated,
    }


def summarize_rotation_alert_backtest(
    decision_log: List[Dict[str, Any]],
    history_provider: Optional[Callable[[str], Any]] = None,
    max_entries: int = 50,
    *,
    alert_backtest: Optional[Dict[str, Any]] = None,
    cache_only: bool = False,
) -> Dict[str, Any]:
    """Summarize 5D forward-return accuracy across the three sector-rotation alert buckets.

    Returns immediately without hitting market-data providers when no sector_rotation rows exist.
    Reuses ``alert_backtest`` when supplied; when ``cache_only=True`` never triggers live network fetches.
    """
    raw_list = list(decision_log) if isinstance(decision_log, list) else []
    rot_entries = [
        e for e in _flatten_decision_entries(raw_list)
        if _is_alert_decision_entry(e)
        and str((e.get("votes") if isinstance(e.get("votes"), dict) else {}).get("alert_source") or "").strip().lower() == "sector_rotation"
    ]

    empty_buckets = {
        sig: {
            "rule_key": f"sector_rotation:{sig}",
            "logged": 0,
            "evaluated": 0,
            "pending": 0,
            "hits": 0,
            "false_alarms": 0,
            "hit_rate_pct": None,
            "false_alarm_rate_pct": None,
            "avg_vs_spy_5d_pct": None,
            "hit_avg_strength": None,
            "false_alarm_avg_strength": None,
            "hit_avg_rvol_5d": None,
            "false_alarm_avg_rvol_5d": None,
        }
        for sig in ROTATION_SIGNAL_BUCKETS
    }
    if not rot_entries:
        return {
            "total_logged": 0,
            "evaluated_count": 0,
            "pending_count": 0,
            "hit_rate_pct": None,
            "false_alarm_rate_pct": None,
            "avg_vs_spy_5d_pct": None,
            "by_signal": empty_buckets,
            "recent_entries": [],
        }

    # Count deduplicated logged rows per signal so pending count matches backtest_alert_log dedupe rules.
    logged_by_sig: Dict[str, int] = {sig: 0 for sig in ROTATION_SIGNAL_BUCKETS}
    seen_dedupe: set = set()
    for e in rot_entries:
        ticker = _extract_ticker_from_entry(e)
        if not ticker:
            continue
        dt = _parse_entry_date_ny(_entry_timestamp(e))
        rk = _alert_rule_group_key(e)
        dk = (dt.strftime("%Y-%m-%d") if dt else "", ticker, rk)
        if dk in seen_dedupe:
            continue
        seen_dedupe.add(dk)
        sig = rk.split(":", 1)[1] if ":" in rk else ""
        if sig in logged_by_sig:
            logged_by_sig[sig] += 1

    if isinstance(alert_backtest, dict):
        eval_entries = [
            it for it in (alert_backtest.get("entries") or [])
            if isinstance(it, dict) and str(it.get("rule") or "").startswith("sector_rotation:")
        ]
        by_rule = {
            k: v for k, v in (alert_backtest.get("by_rule") or {}).items()
            if str(k).startswith("sector_rotation:")
        }
    else:
        def _wrapped_provider(symbol: str) -> Any:
            if history_provider is not None:
                res = history_provider(symbol)
                if res is not None and not getattr(res, "empty", True):
                    return res
            else:
                cached_df = _lookup_cached_history(symbol)
                if cached_df is not None:
                    return cached_df
            try:
                try:
                    from sector_rotation import snapshot_as_dataframe
                except ImportError:
                    from python.sector_rotation import snapshot_as_dataframe
                df = snapshot_as_dataframe(symbol)
                if df is not None and not getattr(df, "empty", True):
                    return df
            except Exception:
                pass
            if history_provider is not None or cache_only:
                return None
            return _default_history_provider(symbol)

        bt = backtest_alert_log(rot_entries, history_provider=_wrapped_provider, max_entries=max_entries)
        by_rule = bt.get("by_rule") or {}
        eval_entries = bt.get("entries") or []

    def _avg_snap(items: List[Dict[str, Any]], key: str) -> Optional[float]:
        vals = []
        for it in items:
            snap = it.get("rotation_snapshot")
            if isinstance(snap, dict):
                v = _safe_float(snap.get(key))
                if v is not None:
                    vals.append(v)
        return round(sum(vals) / len(vals), 2) if vals else None

    by_signal: Dict[str, Dict[str, Any]] = {}
    total_eval = 0
    total_hits = 0
    vs_spy_vals: List[float] = []
    for sig in ROTATION_SIGNAL_BUCKETS:
        rk = f"sector_rotation:{sig}"
        stats = by_rule.get(rk) or {}
        sig_entries = [it for it in eval_entries if it.get("rule") == rk]
        hits_list = [it for it in sig_entries if it.get("hit")]
        fa_list = [it for it in sig_entries if not it.get("hit")]
        eval_cnt = int(stats.get("count") or len(sig_entries))
        logged_cnt = logged_by_sig[sig]
        hits_cnt = int(stats.get("hits") or len(hits_list))
        fa_cnt = int(stats.get("false_alarms") or len(fa_list))
        total_eval += eval_cnt
        total_hits += hits_cnt
        for it in sig_entries:
            v = _safe_float(it.get("vs_spy_5d_pct"))
            if v is not None:
                vs_spy_vals.append(v)
        by_signal[sig] = {
            "rule_key": rk,
            "logged": logged_cnt,
            "evaluated": eval_cnt,
            "pending": max(0, logged_cnt - eval_cnt),
            "hits": hits_cnt,
            "false_alarms": fa_cnt,
            "hit_rate_pct": stats.get("hit_rate_pct") if stats else (round((hits_cnt / eval_cnt) * 100.0, 1) if eval_cnt else None),
            "false_alarm_rate_pct": stats.get("false_alarm_rate_pct") if stats else (round((fa_cnt / eval_cnt) * 100.0, 1) if eval_cnt else None),
            "avg_vs_spy_5d_pct": stats.get("avg_vs_spy_5d_pct"),
            "hit_avg_strength": _avg_snap(hits_list, "strength_score"),
            "false_alarm_avg_strength": _avg_snap(fa_list, "strength_score"),
            "hit_avg_rvol_5d": _avg_snap(hits_list, "rvol_5d"),
            "false_alarm_avg_rvol_5d": _avg_snap(fa_list, "rvol_5d"),
        }

    overall_hit = round((total_hits / total_eval) * 100.0, 1) if total_eval else None
    total_logged = sum(logged_by_sig.values())
    return {
        "total_logged": total_logged,
        "evaluated_count": total_eval,
        "pending_count": max(0, total_logged - total_eval),
        "hit_rate_pct": overall_hit,
        "false_alarm_rate_pct": round(100.0 - overall_hit, 1) if overall_hit is not None else None,
        "avg_vs_spy_5d_pct": round(sum(vs_spy_vals) / len(vs_spy_vals), 2) if vs_spy_vals else None,
        "by_signal": by_signal,
        "recent_entries": eval_entries[-10:],
    }
