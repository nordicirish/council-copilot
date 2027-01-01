"""
Daily Portfolio Gains & Losses Engine (exact Decimal).

Provides:
1. Cash-flow-adjusted daily P&L (USD & EUR), Time-Weighted Return (TWR %),
   per-ticker daily attribution, and SPY benchmark comparison.
2. Hybrid persistence:
   - Automated post-close EOD snapshots at 16:30 America/New_York (trading days,
     with startup catch-up and manual refresh).
   - Historical backfill walking backwards from current holdings + trade_journal
     + external cash flows + historical daily closes + EURUSD=X closes.
3. Dashboard report builder with live intraday "Today" overlay (ephemeral until
   16:30 ET close), range slicing (1M / 3M / 6M / YTD / ALL), and KPIs.
"""

from __future__ import annotations

import datetime as _dt
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import os
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

try:
    from fx_rates import get_eurusd as _get_live_eurusd
except ImportError:
    from python.fx_rates import get_eurusd as _get_live_eurusd

try:
    from yahoo_throttle import YAHOO_THROTTLE, is_rate_limit_error
except ImportError:
    try:
        from python.yahoo_throttle import YAHOO_THROTTLE, is_rate_limit_error
    except ImportError:
        YAHOO_THROTTLE = None
        def is_rate_limit_error(_exc: Any) -> bool:
            return False

NY_TZ = ZoneInfo("America/New_York")
SNAPSHOT_HOUR_ET = 16
SNAPSHOT_MINUTE_ET = 30
CHECK_INTERVAL_SECONDS = 900
STARTUP_DELAY_SECONDS = 75
FAILURE_RETRY_COOLDOWN_SECONDS = 3600

BENCHMARK_TICKER = "SPY"
FX_SYMBOL = "EURUSD=X"
DEFAULT_BACKFILL_SESSIONS = 90
MAX_BACKFILL_SESSIONS = 180

CENT = Decimal("0.01")
PCT_QUANT = Decimal("0.01")
PRICE_QUANT = Decimal("0.0001")
FX_QUANT = Decimal("0.000001")
ZERO = Decimal("0")
HUNDRED = Decimal("100")

RANGE_SESSIONS: Dict[str, Optional[int]] = {
    "1M": 21,
    "3M": 63,
    "6M": 126,
    "YTD": None,
    "ALL": None,
}

_HIST_LOCK = threading.RLock()
_HIST_CACHE: Dict[str, Tuple[float, Dict[_dt.date, Decimal]]] = {}
_HIST_TTL_SEC = 21600
_HIST_NEG_TTL_SEC = 300

_SCHED_RUN_LOCK = threading.Lock()
_last_failure_monotonic: float = 0.0


def is_auto_enabled() -> bool:
    """Whether the 16:30 ET EOD portfolio snapshot scheduler is active (opt-out via PORTFOLIO_SNAPSHOT_AUTO=0)."""
    raw = str(os.environ.get("PORTFOLIO_SNAPSHOT_AUTO", "1")).strip().lower()
    return raw not in {"0", "false", "off", "no"}


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _is_trading_day(day: _dt.date) -> bool:
    """Whether the US market has a session on `day`: not a weekend or an exchange holiday."""
    if day.weekday() >= 5:
        return False
    try:
        from fetch_stocks import is_market_holiday
    except ImportError:
        from python.fetch_stocks import is_market_holiday
    return not is_market_holiday(day)


def last_completed_session(now: Optional[_dt.datetime] = None) -> _dt.date:
    """Latest NY trading date (no weekends or exchange holidays) whose 16:30 America/New_York post-close settlement window has passed."""
    eff_now = (now or _dt.datetime.now(NY_TZ)).astimezone(NY_TZ)
    if (eff_now.hour, eff_now.minute) >= (SNAPSHOT_HOUR_ET, SNAPSHOT_MINUTE_ET):
        day = eff_now.date()
    else:
        day = eff_now.date() - _dt.timedelta(days=1)
    while not _is_trading_day(day):
        day -= _dt.timedelta(days=1)
    return day


def _q(val: Decimal, quant: Decimal = CENT) -> Decimal:
    return val.quantize(quant, rounding=ROUND_HALF_UP)


def _bar_to_positive_decimal(raw: Any, quant: Decimal = PRICE_QUANT) -> Optional[Decimal]:
    """Converts a market bar numeric value (e.g. pandas float64 / Decimal / str) to an exact positive Decimal."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        dec = raw
    else:
        try:
            f = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f) or f <= 0.0:
            return None
        try:
            dec = Decimal(str(f))
        except InvalidOperation:
            return None
    if not dec.is_finite() or dec <= ZERO:
        return None
    return _q(dec, quant)


def _parse_iso_to_ny_date(raw: Any) -> Optional[_dt.date]:
    if not raw:
        return None
    s = str(raw).strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        try:
            return _dt.date.fromisoformat(s)
        except ValueError:
            return None
    if s.endswith("-00:00"):
        return None
    iso = f"{s[:-1]}+00:00" if s.endswith(("Z", "z")) else s
    try:
        dt = _dt.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(NY_TZ).date()


def _extract_closes_from_df(
    df: Any,
    *,
    quant: Decimal = PRICE_QUANT,
    max_date: Optional[_dt.date] = None,
) -> Dict[_dt.date, Decimal]:
    """Extracts {ny_date: exact Decimal close} from an OHLCV DataFrame."""
    if df is None or getattr(df, "empty", True):
        return {}
    if "Close" not in getattr(df, "columns", ()):
        return {}
    closes: Dict[_dt.date, Decimal] = {}
    for idx_val, row in df.iterrows():
        try:
            if hasattr(idx_val, "tzinfo") and idx_val.tzinfo is not None:
                bar_date = idx_val.tz_convert("America/New_York").date() if hasattr(idx_val, "tz_convert") else idx_val.astimezone(NY_TZ).date()
            elif hasattr(idx_val, "date"):
                bar_date = idx_val.date()
            else:
                bar_date = _dt.date.fromisoformat(str(idx_val)[:10])
        except Exception:
            continue
        if max_date is not None and bar_date > max_date:
            continue
        val = _bar_to_positive_decimal(row["Close"], quant=quant)
        if val is not None:
            closes[bar_date] = val
    return closes


def _lookup_cached_ticker_df(symbol: str) -> Any:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    try:
        from fetch_stocks import cache
        df = cache.history.get(sym)
        if df is not None and not getattr(df, "empty", True):
            return df
    except Exception:
        try:
            from python.fetch_stocks import cache
            df = cache.history.get(sym)
            if df is not None and not getattr(df, "empty", True):
                return df
        except Exception:
            pass
    return None


def _default_close_history_provider(
    symbol: str,
    *,
    max_date: Optional[_dt.date] = None,
    quant: Decimal = PRICE_QUANT,
) -> Dict[_dt.date, Decimal]:
    """Loads daily closes for a stock, SPY, or EURUSD=X with cache + Yahoo fallback."""
    sym = str(symbol or "").strip().upper()
    if not sym:
        return {}

    if sym != FX_SYMBOL:
        cached_df = _lookup_cached_ticker_df(sym)
        if cached_df is not None:
            closes = _extract_closes_from_df(cached_df, quant=quant, max_date=max_date)
            if closes:
                return closes

    now_mono = time.time()
    cache_key = f"{sym}:{quant}"
    with _HIST_LOCK:
        hit = _HIST_CACHE.get(cache_key)
        if hit is not None:
            ttl = _HIST_TTL_SEC if hit[1] else _HIST_NEG_TTL_SEC
            if (now_mono - hit[0]) < ttl:
                if max_date is None:
                    return dict(hit[1])
                return {d: v for d, v in hit[1].items() if d <= max_date}

    if YAHOO_THROTTLE is not None and YAHOO_THROTTLE.cooling_down():
        return {}

    closes: Dict[_dt.date, Decimal] = {}
    try:
        import yfinance as yf
        df = yf.Ticker(sym).history(period="1y", auto_adjust=False)
        closes = _extract_closes_from_df(df, quant=quant, max_date=None)
    except Exception as exc:
        if YAHOO_THROTTLE is not None and is_rate_limit_error(exc):
            YAHOO_THROTTLE.record_rate_limited(f"portfolio_perf:{sym}")
        closes = {}

    with _HIST_LOCK:
        _HIST_CACHE[cache_key] = (now_mono, dict(closes))

    if max_date is None:
        return closes
    return {d: v for d, v in closes.items() if d <= max_date}


def _resolve_close_on_or_before(
    series: Dict[_dt.date, Decimal],
    target_date: _dt.date,
    *,
    max_stale_days: int = 7,
) -> Optional[Decimal]:
    """Exact close on `target_date`, or most recent prior close within `max_stale_days` (handles FX/holiday gaps)."""
    if not series:
        return None
    if target_date in series:
        return series[target_date]
    for offset in range(1, max_stale_days + 1):
        prev = target_date - _dt.timedelta(days=offset)
        if prev in series:
            return series[prev]
    return None


def _map_date_to_session(raw_date: _dt.date, session_dates: Sequence[_dt.date]) -> Optional[_dt.date]:
    """Maps a calendar date to itself if it's a trading session, else the next trading session in `session_dates`."""
    if not session_dates:
        return None
    if raw_date < session_dates[0]:
        return None
    for sd in session_dates:
        if sd >= raw_date:
            return sd
    return None


def _normalize_positions_map(positions_list: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for p in positions_list:
        if not isinstance(p, dict):
            continue
        t = str(p.get("ticker") or "").strip().upper()
        if t:
            out[t] = p
    return out


def compute_snapshot_chain(
    raw_snapshots: Sequence[Dict[str, Any]],
    cash_flows: Sequence[Dict[str, Any]],
    trades: Sequence[Dict[str, Any]],
    spy_closes: Optional[Dict[_dt.date, Decimal]] = None,
) -> List[Dict[str, Any]]:
    """
    Computes exact-Decimal daily P&L, cash-flow-adjusted daily return %, cumulative TWR %,
    daily realized P&L, SPY benchmark return %, and per-ticker daily attribution across
    chronologically sorted portfolio snapshots.
    """
    if not raw_snapshots:
        return []

    ordered = sorted(raw_snapshots, key=lambda r: str(r["session_date"]))
    session_dates = [_dt.date.fromisoformat(str(r["session_date"])) for r in ordered]
    spy_map = spy_closes or {}

    # Aggregate external cash flows mapped onto trading sessions
    flows_by_session: Dict[_dt.date, List[Dict[str, Any]]] = {}
    for fl in cash_flows or []:
        fdate = _parse_iso_to_ny_date(fl.get("session_date"))
        if fdate is None:
            continue
        mapped = _map_date_to_session(fdate, session_dates)
        if mapped is not None:
            flows_by_session.setdefault(mapped, []).append(fl)

    # Aggregate trade_journal trades by NY trading session date
    trades_by_session: Dict[_dt.date, List[Dict[str, Any]]] = {}
    for tr in trades or []:
        tdate = _parse_iso_to_ny_date(tr.get("executed_at_utc"))
        if tdate is None:
            continue
        mapped = _map_date_to_session(tdate, session_dates)
        if mapped is not None:
            trades_by_session.setdefault(mapped, []).append(tr)

    twr_factor = Decimal("1")
    results: List[Dict[str, Any]] = []
    prev_row: Optional[Dict[str, Any]] = None
    prev_spy: Optional[Decimal] = None

    for idx, snap in enumerate(ordered):
        sdate = session_dates[idx]
        sdate_str = sdate.isoformat()
        eq_usd = _q(Decimal(str(snap["total_equity_usd"])), CENT)
        eq_eur = _q(Decimal(str(snap["total_equity_eur"])), CENT)
        hold_usd = _q(Decimal(str(snap["holdings_value_usd"])), CENT)
        hold_eur = _q(Decimal(str(snap["holdings_value_eur"])), CENT)
        cash_eur = _q(Decimal(str(snap["cash_eur"])), CENT)
        cash_usd = _q(Decimal(str(snap["cash_usd"])), CENT)
        fx_rate = _q(Decimal(str(snap["eurusd_rate"])), FX_QUANT)

        # Sum external cash flows for this session
        cf_eur = Decimal("0.00")
        cf_usd = Decimal("0.00")
        for fl in flows_by_session.get(sdate, ()):
            amt_eur = Decimal(str(fl["amount_eur"]))
            cf_eur += amt_eur
            if fl.get("amount_usd") is not None:
                cf_usd += Decimal(str(fl["amount_usd"]))
            elif fl.get("eurusd_rate") is not None:
                cf_usd += amt_eur * Decimal(str(fl["eurusd_rate"]))
            else:
                cf_usd += amt_eur * fx_rate
        cf_eur = _q(cf_eur, CENT)
        cf_usd = _q(cf_usd, CENT)

        # Sum realized P&L from SELL trades executed on this session
        realized_eur = Decimal("0.00")
        day_trades = trades_by_session.get(sdate, [])
        for tr in day_trades:
            if str(tr.get("side") or "").upper() == "SELL" and tr.get("realized_pnl_eur") is not None:
                realized_eur += Decimal(str(tr["realized_pnl_eur"]))
        realized_eur = _q(realized_eur, CENT)

        # SPY close & daily return
        spy_close = _resolve_close_on_or_before(spy_map, sdate, max_stale_days=3)
        if spy_close is None and snap.get("spy_close") is not None:
            spy_close = _q(Decimal(str(snap["spy_close"])), PRICE_QUANT)
        spy_daily_pct: Optional[Decimal] = None
        if prev_spy is not None and prev_spy > ZERO and spy_close is not None:
            spy_daily_pct = _q(((spy_close - prev_spy) / prev_spy) * HUNDRED, PCT_QUANT)

        # Daily P&L and TWR return %
        daily_pnl_usd: Optional[Decimal] = None
        daily_pnl_eur: Optional[Decimal] = None
        daily_ret_pct: Optional[Decimal] = None

        if prev_row is not None:
            prev_eq_usd = prev_row["total_equity_usd"]
            prev_eq_eur = prev_row["total_equity_eur"]
            daily_pnl_usd = _q(eq_usd - prev_eq_usd - cf_usd, CENT)
            daily_pnl_eur = _q(eq_eur - prev_eq_eur - cf_eur, CENT)
            # Start-of-day capital base: deposits added to capital base so inflows don't inflate % return
            base_usd = prev_eq_usd + (cf_usd if cf_usd > ZERO else ZERO)
            if base_usd > ZERO:
                raw_ret = daily_pnl_usd / base_usd
                daily_ret_pct = _q(raw_ret * HUNDRED, PCT_QUANT)
                twr_factor = twr_factor * (Decimal("1") + raw_ret)

        cum_twr_pct = _q((twr_factor - Decimal("1")) * HUNDRED, PCT_QUANT)

        # Per-ticker daily attribution
        raw_positions = snap.get("positions")
        if raw_positions is None:
            raw_positions = []
        enriched_positions = _compute_ticker_attribution(
            current_positions=raw_positions,
            prev_positions=(prev_row.get("positions") if prev_row is not None else None),
            day_trades=day_trades,
            fx_rate=fx_rate,
            prev_fx_rate=(prev_row["eurusd_rate"] if prev_row is not None else fx_rate),
            holdings_total_usd=hold_usd,
        )

        out_row = {
            "session_date": sdate_str,
            "holdings_value_usd": hold_usd,
            "holdings_value_eur": hold_eur,
            "cash_eur": cash_eur,
            "cash_usd": cash_usd,
            "total_equity_usd": eq_usd,
            "total_equity_eur": eq_eur,
            "eurusd_rate": fx_rate,
            "external_cash_flow_eur": cf_eur,
            "external_cash_flow_usd": cf_usd,
            "daily_pnl_usd": daily_pnl_usd,
            "daily_pnl_eur": daily_pnl_eur,
            "daily_return_pct": daily_ret_pct,
            "cumulative_twr_pct": cum_twr_pct,
            "realized_pnl_eur": realized_eur,
            "spy_close": spy_close,
            "spy_daily_return_pct": spy_daily_pct,
            "source": str(snap.get("source") or "BACKFILLED").upper(),
            "positions": enriched_positions,
            "captured_at_utc": str(snap.get("captured_at_utc") or _utc_now_iso()),
        }
        results.append(out_row)
        prev_row = out_row
        if spy_close is not None:
            prev_spy = spy_close

    return results


def _compute_ticker_attribution(
    *,
    current_positions: Sequence[Dict[str, Any]],
    prev_positions: Optional[Sequence[Dict[str, Any]]],
    day_trades: Sequence[Dict[str, Any]],
    fx_rate: Decimal,
    prev_fx_rate: Decimal,
    holdings_total_usd: Decimal,
) -> List[Dict[str, Any]]:
    """Computes per-ticker daily P&L attribution (including same-day buys/sells) as JSON-safe dicts."""
    cur_map = _normalize_positions_map(current_positions)
    prev_map = _normalize_positions_map(prev_positions or [])
    trades_by_ticker: Dict[str, List[Dict[str, Any]]] = {}
    for tr in day_trades:
        sym = str(tr.get("ticker") or "").strip().upper()
        if sym:
            trades_by_ticker.setdefault(sym, []).append(tr)

    all_tickers = sorted(set(cur_map.keys()) | set(trades_by_ticker.keys()))
    attributed: List[Dict[str, Any]] = []

    for sym in all_tickers:
        cur = cur_map.get(sym)
        prev = prev_map.get(sym)
        shares_cur = Decimal(str(cur["shares"])) if cur and cur.get("shares") is not None else ZERO
        close_cur = Decimal(str(cur["close_usd"])) if cur and cur.get("close_usd") is not None else None
        mv_usd = _q(Decimal(str(cur["market_value_usd"])), CENT) if cur and cur.get("market_value_usd") is not None else Decimal("0.00")
        mv_eur = _q(mv_usd / fx_rate, CENT) if fx_rate > ZERO else Decimal("0.00")
        weight_pct = _q((mv_usd / holdings_total_usd) * HUNDRED, PCT_QUANT) if holdings_total_usd > ZERO and mv_usd > ZERO else Decimal("0.00")

        prev_close = Decimal(str(prev["close_usd"])) if prev and prev.get("close_usd") is not None else None
        prev_shares = Decimal(str(prev["shares"])) if prev and prev.get("shares") is not None else ZERO

        daily_pnl_usd: Optional[Decimal] = None
        daily_pnl_eur: Optional[Decimal] = None
        daily_ret_pct: Optional[Decimal] = None

        if prev_positions is not None:
            sym_trades = trades_by_ticker.get(sym, [])
            if not sym_trades:
                if close_cur is not None and prev_close is not None and shares_cur > ZERO:
                    daily_pnl_usd = _q(shares_cur * (close_cur - prev_close), CENT)
                    prev_mv_eur = (prev_shares * prev_close) / prev_fx_rate if prev_fx_rate > ZERO else ZERO
                    daily_pnl_eur = _q(mv_eur - prev_mv_eur, CENT)
                    if prev_close > ZERO:
                        daily_ret_pct = _q(((close_cur - prev_close) / prev_close) * HUNDRED, PCT_QUANT)
            else:
                # Reconcile same-day buys & sells:
                # Daily P&L = (ending_mv - beginning_mv) - net_cash_invested_in_ticker
                prev_mv_usd = (prev_shares * prev_close) if (prev_close is not None and prev_shares > ZERO) else ZERO
                prev_mv_eur = prev_mv_usd / prev_fx_rate if prev_fx_rate > ZERO else ZERO
                net_invested_usd = ZERO
                net_invested_eur = ZERO
                for tr in sym_trades:
                    t_shares = Decimal(str(tr["shares"]))
                    t_price = Decimal(str(tr["price_usd"]))
                    t_fx = Decimal(str(tr.get("eurusd_rate") or fx_rate))
                    gross_usd = t_shares * t_price
                    fee_usd = ZERO
                    if tr.get("fee") is not None:
                        fee_val = Decimal(str(tr["fee"]))
                        fee_ccy = str(tr.get("fee_currency") or "EUR").upper()
                        fee_usd = fee_val if fee_ccy == "USD" else (fee_val * t_fx)
                    if str(tr.get("side") or "").upper() == "BUY":
                        net_invested_usd += gross_usd + fee_usd
                        net_invested_eur += (gross_usd + fee_usd) / t_fx if t_fx > ZERO else ZERO
                    else:
                        net_invested_usd -= (gross_usd - fee_usd)
                        net_invested_eur -= (gross_usd - fee_usd) / t_fx if t_fx > ZERO else ZERO
                daily_pnl_usd = _q((mv_usd - prev_mv_usd) - net_invested_usd, CENT)
                daily_pnl_eur = _q((mv_eur - prev_mv_eur) - net_invested_eur, CENT)
                if prev_close is not None and prev_close > ZERO and close_cur is not None:
                    daily_ret_pct = _q(((close_cur - prev_close) / prev_close) * HUNDRED, PCT_QUANT)

        attributed.append({
            "ticker": sym,
            "shares": str(shares_cur.normalize()) if shares_cur > ZERO else "0",
            "close_usd": str(_q(close_cur, PRICE_QUANT)) if close_cur is not None else None,
            "market_value_usd": str(mv_usd),
            "market_value_eur": str(mv_eur),
            "weight_pct": str(weight_pct),
            "daily_pnl_usd": str(daily_pnl_usd) if daily_pnl_usd is not None else None,
            "daily_pnl_eur": str(daily_pnl_eur) if daily_pnl_eur is not None else None,
            "daily_return_pct": str(daily_ret_pct) if daily_ret_pct is not None else None,
        })

    attributed.sort(
        key=lambda item: abs(Decimal(item["daily_pnl_usd"])) if item["daily_pnl_usd"] is not None else Decimal(item["market_value_usd"]),
        reverse=True,
    )
    return attributed


def _build_single_day_base_snapshot(
    *,
    session_date: _dt.date,
    holdings_shares: Dict[str, Decimal],
    cash_eur: Decimal,
    price_by_ticker: Dict[str, Optional[Decimal]],
    fx_rate: Decimal,
    source: str,
    captured_at_utc: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Constructs an unchained daily snapshot from shares, cash EUR, close prices, and FX rate."""
    if fx_rate <= ZERO:
        return None
    hold_usd = ZERO
    positions: List[Dict[str, Any]] = []
    unpriced_held = 0
    for sym in sorted(holdings_shares.keys()):
        sh = holdings_shares[sym]
        if sh <= ZERO:
            continue
        px = price_by_ticker.get(sym)
        if px is None or px <= ZERO:
            unpriced_held += 1
            continue
        mv_usd = _q(sh * px, CENT)
        mv_eur = _q(mv_usd / fx_rate, CENT)
        hold_usd += mv_usd
        positions.append({
            "ticker": sym,
            "shares": str(sh.normalize()),
            "close_usd": str(_q(px, PRICE_QUANT)),
            "market_value_usd": str(mv_usd),
            "market_value_eur": str(mv_eur),
        })

    # Fail closed if all held positions lacked prices while shares > 0
    held_count = sum(1 for sh in holdings_shares.values() if sh > ZERO)
    if held_count > 0 and unpriced_held == held_count:
        return None

    hold_usd = _q(hold_usd, CENT)
    hold_eur = _q(hold_usd / fx_rate, CENT)
    c_eur = _q(max(ZERO, cash_eur), CENT)
    c_usd = _q(c_eur * fx_rate, CENT)
    eq_usd = _q(hold_usd + c_usd, CENT)
    eq_eur = _q(hold_eur + c_eur, CENT)

    return {
        "session_date": session_date.isoformat(),
        "holdings_value_usd": hold_usd,
        "holdings_value_eur": hold_eur,
        "cash_eur": c_eur,
        "cash_usd": c_usd,
        "total_equity_usd": eq_usd,
        "total_equity_eur": eq_eur,
        "eurusd_rate": _q(fx_rate, FX_QUANT),
        "source": source,
        "positions": positions,
        "captured_at_utc": captured_at_utc or _utc_now_iso(),
    }


def backfill_daily_snapshots(
    persistence_service: Any,
    *,
    lookback_sessions: int = DEFAULT_BACKFILL_SESSIONS,
    history_provider: Optional[Callable[[str], Dict[_dt.date, Decimal]]] = None,
    fx_history_provider: Optional[Callable[[], Dict[_dt.date, Decimal]]] = None,
    live_fx_provider: Optional[Callable[[], Optional[Decimal]]] = None,
    now: Optional[_dt.datetime] = None,
    caller_role: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Reconstructs missing historical trading sessions backwards from current portfolio holdings,
    EUR cash, trade_journal fills, and external cash flows, then recalculates and saves the
    full snapshot chain without overwriting existing EOD_SNAPSHOT holdings/cash/prices.
    """
    end_session = last_completed_session(now)
    lookback = max(5, min(MAX_BACKFILL_SESSIONS, int(lookback_sessions or DEFAULT_BACKFILL_SESSIONS)))

    basket = persistence_service.get_portfolio_basket()
    trades = persistence_service.list_trades(limit=2000)
    cash_flows = persistence_service.list_cash_flows(limit=2000)
    existing_snaps = persistence_service.list_daily_snapshots(limit=2000)
    existing_by_date = {str(s["session_date"]): s for s in existing_snaps}

    def _get_hist(sym: str) -> Dict[_dt.date, Decimal]:
        if history_provider is not None:
            return history_provider(sym) or {}
        return _default_close_history_provider(sym, max_date=end_session, quant=PRICE_QUANT)

    def _get_fx_hist() -> Dict[_dt.date, Decimal]:
        if fx_history_provider is not None:
            return fx_history_provider() or {}
        return _default_close_history_provider(FX_SYMBOL, max_date=end_session, quant=FX_QUANT)

    def _get_live_fx() -> Optional[Decimal]:
        if live_fx_provider is not None:
            return live_fx_provider()
        q = _get_live_eurusd()
        return q.rate if q is not None else None

    spy_closes = _get_hist(BENCHMARK_TICKER)
    spy_dates = sorted(d for d in spy_closes.keys() if d <= end_session)
    if not spy_dates:
        return {
            "status": "skipped",
            "reason": "SPY historical daily closes unavailable",
            "written_count": 0,
            "total_snapshots": len(existing_snaps),
        }

    # Determine backfill window: at least `lookback` sessions, or back to earliest trade within MAX_BACKFILL_SESSIONS
    earliest_trade_date: Optional[_dt.date] = None
    for tr in trades:
        td = _parse_iso_to_ny_date(tr.get("executed_at_utc"))
        if td is not None and (earliest_trade_date is None or td < earliest_trade_date):
            earliest_trade_date = td

    window_dates = spy_dates[-lookback:]
    if earliest_trade_date is not None and earliest_trade_date < window_dates[0]:
        extended = [d for d in spy_dates if d >= earliest_trade_date][-MAX_BACKFILL_SESSIONS:]
        if len(extended) > len(window_dates):
            window_dates = extended

    # Current state (after all recorded trades & cash flows up through today)
    cur_shares: Dict[str, Decimal] = {}
    for item in basket.get("portfolio") or []:
        sym = str(item.get("ticker") or "").strip().upper()
        sh = Decimal(str(item.get("shares") or "0"))
        if sym and sh > ZERO:
            cur_shares[sym] = sh
    cur_cash_eur = Decimal(str(basket.get("unallocated_cash_eur") or "0"))

    # Collect every ticker ever held in current holdings or trade_journal
    all_tickers = set(cur_shares.keys())
    for tr in trades:
        sym = str(tr.get("ticker") or "").strip().upper()
        if sym:
            all_tickers.add(sym)

    ticker_closes: Dict[str, Dict[_dt.date, Decimal]] = {sym: _get_hist(sym) for sym in sorted(all_tickers)}
    fx_closes = _get_fx_hist()
    live_fx = _get_live_fx()

    # Index trades and cash flows by calendar date so we can reverse events occurring AFTER each session_date
    trades_with_dates: List[Tuple[_dt.date, Dict[str, Any]]] = []
    for tr in trades:
        td = _parse_iso_to_ny_date(tr.get("executed_at_utc"))
        if td is not None:
            trades_with_dates.append((td, tr))
    trades_with_dates.sort(key=lambda pair: (pair[0], str(pair[1].get("executed_at_utc") or "")), reverse=True)

    flows_with_dates: List[Tuple[_dt.date, Dict[str, Any]]] = []
    for fl in cash_flows:
        fd = _parse_iso_to_ny_date(fl.get("session_date"))
        if fd is not None:
            flows_with_dates.append((fd, fl))
    flows_with_dates.sort(key=lambda pair: pair[0], reverse=True)

    # Walk backwards through window_dates from newest to oldest
    working_shares = dict(cur_shares)
    working_cash = cur_cash_eur
    trade_idx = 0
    flow_idx = 0

    reconstructed_by_date: Dict[str, Dict[str, Any]] = {}
    captured_iso = _utc_now_iso()

    for sdate in reversed(window_dates):
        # Reverse any trades executed strictly AFTER `sdate`
        while trade_idx < len(trades_with_dates) and trades_with_dates[trade_idx][0] > sdate:
            _, tr = trades_with_dates[trade_idx]
            trade_idx += 1
            sym = str(tr.get("ticker") or "").strip().upper()
            side = str(tr.get("side") or "").upper()
            t_shares = Decimal(str(tr.get("shares") or "0"))
            cash_before = tr.get("cash_eur_before")
            cash_after = tr.get("cash_eur_after")
            if side == "BUY":
                working_shares[sym] = max(ZERO, working_shares.get(sym, ZERO) - t_shares)
            elif side == "SELL":
                working_shares[sym] = working_shares.get(sym, ZERO) + t_shares
            if cash_before is not None and cash_after is not None:
                # Reverse cash delta of the trade
                working_cash = max(ZERO, working_cash + (Decimal(str(cash_before)) - Decimal(str(cash_after))))

        # Reverse any external cash flows occurring strictly AFTER `sdate`
        while flow_idx < len(flows_with_dates) and flows_with_dates[flow_idx][0] > sdate:
            _, fl = flows_with_dates[flow_idx]
            flow_idx += 1
            working_cash = max(ZERO, working_cash - Decimal(str(fl["amount_eur"])))

        sdate_str = sdate.isoformat()
        existing = existing_by_date.get(sdate_str)
        if existing is not None and existing.get("source") == "EOD_SNAPSHOT":
            # Always preserve recorded EOD_SNAPSHOT holdings/cash/prices
            reconstructed_by_date[sdate_str] = existing
            continue

        fx_rate = _resolve_close_on_or_before(fx_closes, sdate, max_stale_days=7) or live_fx
        if fx_rate is None or fx_rate <= ZERO:
            continue

        day_prices = {
            sym: _resolve_close_on_or_before(ticker_closes.get(sym, {}), sdate, max_stale_days=5)
            for sym, sh in working_shares.items()
            if sh > ZERO
        }
        base = _build_single_day_base_snapshot(
            session_date=sdate,
            holdings_shares=working_shares,
            cash_eur=working_cash,
            price_by_ticker=day_prices,
            fx_rate=fx_rate,
            source="BACKFILLED",
            captured_at_utc=captured_iso,
        )
        if base is not None:
            reconstructed_by_date[sdate_str] = base

    # Include any older stored snapshots outside the backfill window so the TWR chain stays continuous
    for sdate_str, snap in existing_by_date.items():
        if sdate_str not in reconstructed_by_date:
            reconstructed_by_date[sdate_str] = snap

    if not reconstructed_by_date:
        return {
            "status": "empty",
            "reason": "No priced sessions could be reconstructed",
            "written_count": 0,
            "total_snapshots": len(existing_snaps),
        }

    chained = compute_snapshot_chain(
        list(reconstructed_by_date.values()),
        cash_flows=cash_flows,
        trades=trades,
        spy_closes=spy_closes,
    )
    written = persistence_service.upsert_daily_snapshots(
        chained,
        overwrite_eod=False,
        recompute_derived_only=True,
        caller_role=caller_role,
    )
    return {
        "status": "success",
        "written_count": len(written),
        "total_snapshots": len(chained),
        "start_date": chained[0]["session_date"],
        "end_date": chained[-1]["session_date"],
    }


def capture_eod_snapshot(
    persistence_service: Any,
    *,
    session_date: Optional[_dt.date] = None,
    history_provider: Optional[Callable[[str], Dict[_dt.date, Decimal]]] = None,
    fx_history_provider: Optional[Callable[[], Dict[_dt.date, Decimal]]] = None,
    live_quote_provider: Optional[Callable[[str], Optional[Decimal]]] = None,
    live_fx_provider: Optional[Callable[[], Optional[Decimal]]] = None,
    now: Optional[_dt.datetime] = None,
    caller_role: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Captures an authoritative `EOD_SNAPSHOT` for `session_date` (default: latest completed
    16:30 ET trading session) and recalculates the persisted daily P&L / TWR chain.
    """
    eff_now = (now or _dt.datetime.now(NY_TZ)).astimezone(NY_TZ)
    target_date = session_date or last_completed_session(eff_now)
    target_str = target_date.isoformat()

    basket = persistence_service.get_portfolio_basket()
    holdings_shares: Dict[str, Decimal] = {}
    for item in basket.get("portfolio") or []:
        sym = str(item.get("ticker") or "").strip().upper()
        sh = Decimal(str(item.get("shares") or "0"))
        if sym and sh > ZERO:
            holdings_shares[sym] = sh
    cash_eur = Decimal(str(basket.get("unallocated_cash_eur") or "0"))

    def _get_hist(sym: str) -> Dict[_dt.date, Decimal]:
        if history_provider is not None:
            return history_provider(sym) or {}
        return _default_close_history_provider(sym, max_date=target_date, quant=PRICE_QUANT)

    def _get_fx_hist() -> Dict[_dt.date, Decimal]:
        if fx_history_provider is not None:
            return fx_history_provider() or {}
        return _default_close_history_provider(FX_SYMBOL, max_date=target_date, quant=FX_QUANT)

    def _get_live_fx() -> Optional[Decimal]:
        if live_fx_provider is not None:
            return live_fx_provider()
        q = _get_live_eurusd()
        return q.rate if q is not None else None

    fx_closes = _get_fx_hist()
    fx_rate = _resolve_close_on_or_before(fx_closes, target_date, max_stale_days=5) or _get_live_fx()
    if fx_rate is None or fx_rate <= ZERO:
        return {
            "status": "skipped",
            "reason": "EUR/USD rate unavailable for EOD snapshot",
            "session_date": target_str,
        }

    spy_closes = _get_hist(BENCHMARK_TICKER)
    day_prices: Dict[str, Optional[Decimal]] = {}
    for sym in sorted(holdings_shares.keys()):
        series = _get_hist(sym)
        px = series.get(target_date)
        if px is None and live_quote_provider is not None and target_date == eff_now.date():
            px = live_quote_provider(sym)
        if px is None:
            px = _resolve_close_on_or_before(series, target_date, max_stale_days=5)
        day_prices[sym] = px

    base = _build_single_day_base_snapshot(
        session_date=target_date,
        holdings_shares=holdings_shares,
        cash_eur=cash_eur,
        price_by_ticker=day_prices,
        fx_rate=fx_rate,
        source="EOD_SNAPSHOT",
        captured_at_utc=_utc_now_iso(),
    )
    if base is None:
        return {
            "status": "skipped",
            "reason": "Could not price held positions for EOD snapshot",
            "session_date": target_str,
        }

    existing_snaps = persistence_service.list_daily_snapshots(limit=2000)
    by_date = {str(s["session_date"]): s for s in existing_snaps}
    by_date[target_str] = base

    cash_flows = persistence_service.list_cash_flows(limit=2000)
    trades = persistence_service.list_trades(limit=2000)
    chained = compute_snapshot_chain(
        list(by_date.values()),
        cash_flows=cash_flows,
        trades=trades,
        spy_closes=spy_closes,
    )
    persistence_service.upsert_daily_snapshots(
        chained,
        overwrite_eod=False,
        recompute_derived_only=True,
        caller_role=caller_role,
    )
    # Persist the newly captured EOD snapshot explicitly (upgrading any BACKFILLED row)
    target_row = next(r for r in chained if r["session_date"] == target_str)
    persistence_service.upsert_daily_snapshots(
        [target_row],
        overwrite_eod=True,
        caller_role=caller_role,
    )
    return {
        "status": "success",
        "session_date": target_str,
        "snapshot": _serialize_snapshot(target_row),
    }


def recalculate_snapshot_chain(
    persistence_service: Any,
    *,
    history_provider: Optional[Callable[[str], Dict[_dt.date, Decimal]]] = None,
    caller_role: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Recalculates derived daily P&L, TWR %, and cash flows across all persisted snapshots."""
    existing_snaps = persistence_service.list_daily_snapshots(limit=2000)
    if not existing_snaps:
        return []
    cash_flows = persistence_service.list_cash_flows(limit=2000)
    trades = persistence_service.list_trades(limit=2000)
    needs_spy = any(s.get("spy_close") is None for s in existing_snaps)
    if history_provider is not None:
        spy_closes = history_provider(BENCHMARK_TICKER) or {}
    elif needs_spy:
        spy_closes = _default_close_history_provider(BENCHMARK_TICKER, quant=PRICE_QUANT)
    else:
        spy_closes = {
            _dt.date.fromisoformat(str(s["session_date"])): Decimal(str(s["spy_close"]))
            for s in existing_snaps
            if s.get("spy_close") is not None
        }
    chained = compute_snapshot_chain(
        existing_snaps,
        cash_flows=cash_flows,
        trades=trades,
        spy_closes=spy_closes,
    )
    persistence_service.upsert_daily_snapshots(
        chained,
        overwrite_eod=False,
        recompute_derived_only=True,
        caller_role=caller_role,
    )
    return chained


def _serialize_snapshot(row: Dict[str, Any], *, is_live_today: bool = False) -> Dict[str, Any]:
    def _num_or_none(val: Any) -> Optional[float]:
        if val is None:
            return None
        return float(val)

    return {
        "session_date": str(row["session_date"]),
        "holdings_value_usd": float(row["holdings_value_usd"]),
        "holdings_value_eur": float(row["holdings_value_eur"]),
        "cash_eur": float(row["cash_eur"]),
        "cash_usd": float(row["cash_usd"]),
        "total_equity_usd": float(row["total_equity_usd"]),
        "total_equity_eur": float(row["total_equity_eur"]),
        "eurusd_rate": float(row["eurusd_rate"]),
        "external_cash_flow_eur": float(row["external_cash_flow_eur"]),
        "external_cash_flow_usd": float(row["external_cash_flow_usd"]),
        "daily_pnl_usd": _num_or_none(row.get("daily_pnl_usd")),
        "daily_pnl_eur": _num_or_none(row.get("daily_pnl_eur")),
        "daily_return_pct": _num_or_none(row.get("daily_return_pct")),
        "cumulative_twr_pct": float(row["cumulative_twr_pct"]),
        "period_twr_pct": _num_or_none(row.get("period_twr_pct")),
        "realized_pnl_eur": float(row["realized_pnl_eur"]),
        "spy_close": _num_or_none(row.get("spy_close")),
        "spy_daily_return_pct": _num_or_none(row.get("spy_daily_return_pct")),
        "spy_period_return_pct": _num_or_none(row.get("spy_period_return_pct")),
        "alpha_vs_spy_pct": _num_or_none(row.get("alpha_vs_spy_pct")),
        "source": "LIVE_TODAY" if is_live_today else str(row.get("source") or "BACKFILLED"),
        "is_live_today": is_live_today,
        "positions": row.get("positions") or [],
        "captured_at_utc": str(row.get("captured_at_utc") or ""),
    }


def _serialize_cash_flow(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "flow_id": str(row["flow_id"]),
        "session_date": str(row["session_date"]),
        "flow_type": str(row["flow_type"]),
        "amount_eur": float(row["amount_eur"]),
        "eurusd_rate": float(row["eurusd_rate"]) if row.get("eurusd_rate") is not None else None,
        "amount_usd": float(row["amount_usd"]) if row.get("amount_usd") is not None else None,
        "source": str(row.get("source") or "MANUAL"),
        "note": row.get("note"),
        "recorded_at_utc": str(row.get("recorded_at_utc") or ""),
    }


def build_portfolio_performance_report(
    persistence_service: Any,
    *,
    range_key: str = "3M",
    include_live: bool = True,
    live_quotes: Optional[Dict[str, Decimal]] = None,
    live_spy_price: Optional[Decimal] = None,
    live_fx: Optional[Decimal] = None,
    now: Optional[_dt.datetime] = None,
) -> Dict[str, Any]:
    """
    Builds the dashboard-ready daily portfolio gains & losses report:
    - Re-based period TWR % and SPY benchmark return % starting at 0.00%.
    - Optional ephemeral live "Today" session point during active market day.
    - Summary KPIs in both USD and EUR, win/loss stats, best/worst days, and max drawdown.
    """
    norm_range = str(range_key or "3M").strip().upper()
    if norm_range not in RANGE_SESSIONS:
        norm_range = "3M"

    eff_now = (now or _dt.datetime.now(NY_TZ)).astimezone(NY_TZ)
    all_snaps = persistence_service.list_daily_snapshots(limit=2000)
    cash_flows = persistence_service.list_cash_flows(limit=500)
    trades = persistence_service.list_trades(limit=500)

    # Optionally synthesize ephemeral live "Today" point if today is a trading day newer than latest snapshot
    live_point: Optional[Dict[str, Any]] = None
    today_ny = eff_now.date()
    today_str = today_ny.isoformat()
    latest_stored_date = str(all_snaps[-1]["session_date"]) if all_snaps else ""

    if include_live and today_str > latest_stored_date and live_quotes and _is_trading_day(today_ny):
        fx_val = live_fx
        if fx_val is None:
            q = _get_live_eurusd()
            fx_val = q.rate if q is not None else None
        if fx_val is not None and fx_val > ZERO:
            basket = persistence_service.get_portfolio_basket()
            holdings_shares: Dict[str, Decimal] = {}
            for item in basket.get("portfolio") or []:
                sym = str(item.get("ticker") or "").strip().upper()
                sh = Decimal(str(item.get("shares") or "0"))
                if sym and sh > ZERO:
                    holdings_shares[sym] = sh
            cash_eur = Decimal(str(basket.get("unallocated_cash_eur") or "0"))
            base_live = _build_single_day_base_snapshot(
                session_date=today_ny,
                holdings_shares=holdings_shares,
                cash_eur=cash_eur,
                price_by_ticker=live_quotes,
                fx_rate=fx_val,
                source="EOD_SNAPSHOT",
                captured_at_utc=_utc_now_iso(),
            )
            if base_live is not None:
                # Compute live point chained off the latest persisted snapshot
                spy_live_map: Dict[_dt.date, Decimal] = {}
                if all_snaps and all_snaps[-1].get("spy_close") is not None:
                    spy_live_map[_dt.date.fromisoformat(latest_stored_date)] = Decimal(str(all_snaps[-1]["spy_close"]))
                if live_spy_price is not None and live_spy_price > ZERO:
                    spy_live_map[today_ny] = _q(live_spy_price, PRICE_QUANT)
                chain_in = ([all_snaps[-1]] if all_snaps else []) + [base_live]
                chained_live = compute_snapshot_chain(
                    chain_in,
                    cash_flows=cash_flows,
                    trades=trades,
                    spy_closes=spy_live_map,
                )
                live_point = chained_live[-1]
                live_point["_is_live_today"] = True

    combined = list(all_snaps)
    if live_point is not None:
        combined.append(live_point)

    # Slice to selected range
    if norm_range == "YTD":
        jan1 = f"{eff_now.year:04d}-01-01"
        window = [r for r in combined if str(r["session_date"]) >= jan1]
        if not window and combined:
            window = combined[-1:]
    else:
        n_sess = RANGE_SESSIONS[norm_range]
        window = combined[-n_sess:] if (n_sess is not None and len(combined) > n_sess) else list(combined)

    if not window:
        return {
            "status": "empty",
            "range": norm_range,
            "days": [],
            "cash_flows": [_serialize_cash_flow(f) for f in cash_flows[:50]],
            "summary": None,
            "coverage": {"total_days": 0, "eod_count": 0, "backfilled_count": 0, "has_live_today": False},
        }

    # Re-base period TWR % and SPY cumulative return % to 0.00% at window start
    period_twr_factor = Decimal("1")
    spy_base: Optional[Decimal] = None
    peak_factor = Decimal("1")
    max_dd_pct = Decimal("0.00")

    serialized_days: List[Dict[str, Any]] = []
    period_pnl_usd = Decimal("0.00")
    period_pnl_eur = Decimal("0.00")
    period_realized_eur = Decimal("0.00")
    period_cf_eur = Decimal("0.00")
    period_cf_usd = Decimal("0.00")

    win_days = 0
    loss_days = 0
    flat_days = 0
    up_pnls_usd: List[Decimal] = []
    down_pnls_usd: List[Decimal] = []
    best_day: Optional[Dict[str, Any]] = None
    worst_day: Optional[Dict[str, Any]] = None
    eod_count = 0
    backfilled_count = 0

    for idx, row in enumerate(window):
        is_live = bool(row.get("_is_live_today"))
        if not is_live:
            if row.get("source") == "EOD_SNAPSHOT":
                eod_count += 1
            else:
                backfilled_count += 1

        if idx == 0:
            period_twr_pct = Decimal("0.00")
            if row.get("spy_close") is not None and Decimal(str(row["spy_close"])) > ZERO:
                spy_base = Decimal(str(row["spy_close"]))
            spy_period_pct: Optional[Decimal] = Decimal("0.00") if spy_base is not None else None
        else:
            d_ret = row.get("daily_return_pct")
            if d_ret is not None:
                period_twr_factor = period_twr_factor * (Decimal("1") + (Decimal(str(d_ret)) / HUNDRED))
            period_twr_pct = _q((period_twr_factor - Decimal("1")) * HUNDRED, PCT_QUANT)
            if period_twr_factor > peak_factor:
                peak_factor = period_twr_factor
            if peak_factor > ZERO:
                dd = _q(((period_twr_factor - peak_factor) / peak_factor) * HUNDRED, PCT_QUANT)
                if dd < max_dd_pct:
                    max_dd_pct = dd

            spy_c = row.get("spy_close")
            if spy_base is None and spy_c is not None and Decimal(str(spy_c)) > ZERO:
                spy_base = Decimal(str(spy_c))
                spy_period_pct = Decimal("0.00")
            elif spy_base is not None and spy_c is not None and spy_base > ZERO:
                spy_period_pct = _q(((Decimal(str(spy_c)) - spy_base) / spy_base) * HUNDRED, PCT_QUANT)
            else:
                spy_period_pct = None

            d_usd = row.get("daily_pnl_usd")
            d_eur = row.get("daily_pnl_eur")
            if d_usd is not None:
                d_usd_dec = Decimal(str(d_usd))
                period_pnl_usd += d_usd_dec
                if d_usd_dec > ZERO:
                    win_days += 1
                    up_pnls_usd.append(d_usd_dec)
                elif d_usd_dec < ZERO:
                    loss_days += 1
                    down_pnls_usd.append(d_usd_dec)
                else:
                    flat_days += 1

                day_summary = {
                    "session_date": str(row["session_date"]),
                    "daily_pnl_usd": float(d_usd_dec),
                    "daily_pnl_eur": float(d_eur) if d_eur is not None else None,
                    "daily_return_pct": float(d_ret) if d_ret is not None else None,
                }
                if best_day is None or d_usd_dec > Decimal(str(best_day["daily_pnl_usd"])):
                    best_day = day_summary
                if worst_day is None or d_usd_dec < Decimal(str(worst_day["daily_pnl_usd"])):
                    worst_day = day_summary

            if d_eur is not None:
                period_pnl_eur += Decimal(str(d_eur))

            period_realized_eur += Decimal(str(row.get("realized_pnl_eur") or "0.00"))
            period_cf_eur += Decimal(str(row.get("external_cash_flow_eur") or "0.00"))
            period_cf_usd += Decimal(str(row.get("external_cash_flow_usd") or "0.00"))

        alpha_pct = (
            _q(period_twr_pct - spy_period_pct, PCT_QUANT)
            if spy_period_pct is not None
            else None
        )
        enriched = dict(row)
        enriched["period_twr_pct"] = period_twr_pct
        enriched["spy_period_return_pct"] = spy_period_pct
        enriched["alpha_vs_spy_pct"] = alpha_pct
        serialized_days.append(_serialize_snapshot(enriched, is_live_today=is_live))

    scored_days = win_days + loss_days
    win_rate_pct = float(_q((Decimal(win_days) / Decimal(scored_days)) * HUNDRED, PCT_QUANT)) if scored_days > 0 else None
    last_day = serialized_days[-1]
    first_day = serialized_days[0]

    summary = {
        "start_date": first_day["session_date"],
        "end_date": last_day["session_date"],
        "start_equity_usd": first_day["total_equity_usd"],
        "end_equity_usd": last_day["total_equity_usd"],
        "start_equity_eur": first_day["total_equity_eur"],
        "end_equity_eur": last_day["total_equity_eur"],
        "period_pnl_usd": float(_q(period_pnl_usd, CENT)),
        "period_pnl_eur": float(_q(period_pnl_eur, CENT)),
        "period_twr_pct": last_day["period_twr_pct"],
        "spy_return_pct": last_day["spy_period_return_pct"],
        "alpha_vs_spy_pct": last_day["alpha_vs_spy_pct"],
        "win_days": win_days,
        "loss_days": loss_days,
        "flat_days": flat_days,
        "win_rate_pct": win_rate_pct,
        "best_day": best_day,
        "worst_day": worst_day,
        "max_drawdown_pct": float(max_dd_pct),
        "avg_up_day_usd": float(_q(sum(up_pnls_usd, ZERO) / Decimal(len(up_pnls_usd)), CENT)) if up_pnls_usd else None,
        "avg_down_day_usd": float(_q(sum(down_pnls_usd, ZERO) / Decimal(len(down_pnls_usd)), CENT)) if down_pnls_usd else None,
        "total_realized_pnl_eur": float(_q(period_realized_eur, CENT)),
        "net_external_cash_flow_eur": float(_q(period_cf_eur, CENT)),
        "net_external_cash_flow_usd": float(_q(period_cf_usd, CENT)),
    }

    return {
        "status": "ready",
        "range": norm_range,
        "days": serialized_days,
        "cash_flows": [_serialize_cash_flow(f) for f in cash_flows[:100]],
        "summary": summary,
        "coverage": {
            "total_days": len(serialized_days),
            "eod_count": eod_count,
            "backfilled_count": backfilled_count,
            "has_live_today": live_point is not None,
        },
    }


def run_scheduled_eod_capture(
    persistence_service: Any,
    *,
    now: Optional[_dt.datetime] = None,
    log: Optional[Callable[[str], Any]] = None,
    history_provider: Optional[Callable[[str], Dict[_dt.date, Decimal]]] = None,
    fx_history_provider: Optional[Callable[[], Dict[_dt.date, Decimal]]] = None,
    live_quote_provider: Optional[Callable[[str], Optional[Decimal]]] = None,
    live_fx_provider: Optional[Callable[[], Optional[Decimal]]] = None,
) -> Dict[str, Any]:
    """
    Idempotent post-close capture for `last_completed_session(now)` (16:30 ET on trading days),
    plus automatic initial/gap backfill if prior trading sessions are missing.
    """
    global _last_failure_monotonic
    eff_now = (now or _dt.datetime.now(NY_TZ)).astimezone(NY_TZ)
    target_date = last_completed_session(eff_now)
    target_str = target_date.isoformat()

    if not _SCHED_RUN_LOCK.acquire(blocking=False):
        return {"status": "busy", "skipped": True, "session_date": target_str}

    try:
        existing = persistence_service.list_daily_snapshots(limit=5)
        latest = existing[-1] if existing else None
        # Any recent row, not only the newest: a row saved under a later holiday date must not cause re-captures.
        if any(str(s["session_date"]) == target_str and s.get("source") == "EOD_SNAPSHOT" for s in existing):
            return {"status": "ready", "skipped": True, "already_captured": True, "session_date": target_str}

        # Backfill missing history first if no snapshots exist or there's a multi-day gap
        if latest is None or (_dt.date.fromisoformat(str(latest["session_date"])) < target_date - _dt.timedelta(days=3)):
            if log:
                log(f"[Portfolio Perf] Running historical backfill through {target_str}...")
            backfill_daily_snapshots(
                persistence_service,
                history_provider=history_provider,
                fx_history_provider=fx_history_provider,
                live_fx_provider=live_fx_provider,
                now=eff_now,
            )

        res = capture_eod_snapshot(
            persistence_service,
            session_date=target_date,
            history_provider=history_provider,
            fx_history_provider=fx_history_provider,
            live_quote_provider=live_quote_provider,
            live_fx_provider=live_fx_provider,
            now=eff_now,
        )
        if res.get("status") == "success":
            _last_failure_monotonic = 0.0
            if log:
                log(f"[Portfolio Perf] Captured EOD portfolio snapshot for {target_str}.")
        else:
            _last_failure_monotonic = time.monotonic()
            if log:
                log(f"[Portfolio Perf] EOD snapshot skipped for {target_str}: {res.get('reason')}")
        return res
    except Exception as exc:
        _last_failure_monotonic = time.monotonic()
        if log:
            log(f"[Portfolio Perf] EOD capture failed for {target_str}: {type(exc).__name__}")
        return {"status": "error", "message": f"EOD capture failed ({type(exc).__name__})", "session_date": target_str}
    finally:
        _SCHED_RUN_LOCK.release()


def start_eod_scheduler(
    persistence_service_fn: Callable[[], Any],
    *,
    live_quote_provider: Optional[Callable[[str], Optional[Decimal]]] = None,
    log: Optional[Callable[[str], Any]] = None,
    startup_delay_sec: float = STARTUP_DELAY_SECONDS,
    check_interval_sec: float = CHECK_INTERVAL_SECONDS,
) -> Optional[threading.Thread]:
    """Starts the 16:30 ET trading-day background EOD portfolio snapshot scheduler (daemon thread)."""
    if not is_auto_enabled():
        if log:
            log("[Portfolio Perf] Auto EOD snapshot scheduler disabled (PORTFOLIO_SNAPSHOT_AUTO=0).")
        return None

    stop_wait = threading.Event()

    def _loop() -> None:
        stop_wait.wait(startup_delay_sec)
        while not stop_wait.is_set():
            try:
                in_cooldown = (
                    _last_failure_monotonic > 0
                    and (time.monotonic() - _last_failure_monotonic) < FAILURE_RETRY_COOLDOWN_SECONDS
                )
                if not in_cooldown:
                    service = persistence_service_fn()
                    run_scheduled_eod_capture(
                        service,
                        live_quote_provider=live_quote_provider,
                        log=log,
                    )
            except Exception as exc:
                if log:
                    log(f"[Portfolio Perf] Scheduler tick failed: {type(exc).__name__}")
            stop_wait.wait(check_interval_sec)

    thread = threading.Thread(target=_loop, name="portfolio-eod-scheduler", daemon=True)
    thread.start()
    if log:
        log("[Portfolio Perf] Post-close EOD snapshot scheduler active (16:30 ET on trading days, with startup catch-up).")
    return thread
