"""
Sell Signal vs Actual Holding Performance Evaluator.

Evaluates three sell/exit signal sources against subsequent stock performance ("if held"):
  1. EXECUTED_SELL  — actual Broker sells recorded in `trade_journal` (exact Decimal $ / € impact)
  2. COUNCIL_SELL   — AI Council sell/trim/exit calls in `decision_log`
  3. ALERT_SELL     — Alert Sentinel / Mandate defensive triggers (`ALERT_FIRED`)

Primary verdict basis: absolute post-sell stock move (stock fell = GOOD_SELL / Saved;
stock rose = MISSED_UPSIDE / Premature; within +/-0.5% = NEUTRAL), evaluated across
+5D, +10D, +20D, +60D, and Current (To Today), with vs-SPY alpha, path excursions
(Max Drop Avoided / Max Upside Missed), Followed-vs-Ignored cross-linking, and
subsequent BUY re-entry detection.
"""

from __future__ import annotations

from bisect import bisect_left
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from decision_backtester import (
        BENCHMARK_TICKER,
        _action_friction_pct,
        _adjusted_bar_value,
        _alert_rule_group_key,
        _bar_adj_ratio,
        _bar_close_on_date,
        _default_history_provider,
        _entry_timestamp,
        _extract_action_from_entry,
        _extract_ticker_from_entry,
        _final_bars,
        _flatten_decision_entries,
        _is_alert_decision_entry,
        _is_price_basis_mismatch,
        _parse_entry_datetime_ny,
        _resolve_friction_model,
        _safe_float,
        _sort_key_utc,
        scored_decisions,
    )
except ImportError:
    from python.decision_backtester import (
        BENCHMARK_TICKER,
        _action_friction_pct,
        _adjusted_bar_value,
        _alert_rule_group_key,
        _bar_adj_ratio,
        _bar_close_on_date,
        _default_history_provider,
        _entry_timestamp,
        _extract_action_from_entry,
        _extract_ticker_from_entry,
        _final_bars,
        _flatten_decision_entries,
        _is_alert_decision_entry,
        _is_price_basis_mismatch,
        _parse_entry_datetime_ny,
        _resolve_friction_model,
        _safe_float,
        _sort_key_utc,
        scored_decisions,
    )

SELL_ACTIONS = frozenset({"SELL", "TRIM", "EXIT", "REDUCE", "LIQUIDATE"})
VALID_SOURCES = frozenset({"ALL", "EXECUTED_SELL", "COUNCIL_SELL", "ALERT_SELL"})
HORIZON_SESSIONS: Tuple[Tuple[str, int], ...] = (
    ("5d", 5),
    ("10d", 10),
    ("20d", 20),
    ("60d", 60),
)
VALID_HORIZONS = frozenset({"5d", "10d", "20d", "60d", "current"})
NEUTRAL_BAND_PCT = 0.50
FOLLOW_WINDOW_CALENDAR_DAYS = 4  # covers up to 2 trading sessions across a weekend

CENT = Decimal("0.01")
ZERO = Decimal("0")
HUNDRED = Decimal("100")


def _q(val: Decimal, quant: Decimal = CENT) -> Decimal:
    return val.quantize(quant, rounding=ROUND_HALF_UP)


def _to_dec(raw: Any) -> Optional[Decimal]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    try:
        dec = Decimal(str(raw))
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _classify_verdict(saved_or_missed_pct: Optional[float]) -> str:
    if saved_or_missed_pct is None:
        return "PENDING"
    if saved_or_missed_pct > NEUTRAL_BAND_PCT:
        return "GOOD_SELL"
    if saved_or_missed_pct < -NEUTRAL_BAND_PCT:
        return "MISSED_UPSIDE"
    return "NEUTRAL"


def _evaluate_multi_horizon(
    *,
    df: Any,
    bar_dates: List[date],
    spy_bars: Optional[Tuple[Any, List[date]]],
    signal_date: date,
    logged_price_usd: Optional[float],
    live_price_usd: Optional[float],
    live_spy_price: Optional[float],
    friction_pct: float,
    executed_shares: Optional[Decimal] = None,
    executed_price_usd: Optional[Decimal] = None,
    executed_fee_usd: Optional[Decimal] = None,
    executed_net_proceeds_eur: Optional[Decimal] = None,
    eval_fx_rate: Optional[Decimal] = None,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """
    Evaluates one sell event across +5D, +10D, +20D, +60D, and Current (To Today),
    plus post-sell path excursions (max drop avoided & max upside missed).
    """
    if not bar_dates:
        return "no_history", None

    anchor_pos = bisect_left(bar_dates, signal_date)
    if anchor_pos >= len(bar_dates):
        # Signal is today before today's close bar exists: allow Current evaluation via live quote
        if logged_price_usd is not None and logged_price_usd > 0 and live_price_usd is not None and live_price_usd > 0:
            anchor_price = float(logged_price_usd)
            anchor_date = signal_date
            stock_adj_factor = 1.0
            future_indices: List[int] = []
        else:
            return "pending", None
    else:
        anchor_date = bar_dates[anchor_pos]
        anchor_close = _adjusted_bar_value(df, anchor_pos, "Close")
        if anchor_close is None or anchor_close <= 0:
            return "invalid_price", None
        stock_adj_factor = _bar_adj_ratio(df, anchor_pos)
        if logged_price_usd is not None and logged_price_usd > 0:
            norm_logged = float(logged_price_usd) * stock_adj_factor
            if _is_price_basis_mismatch(df, anchor_pos, norm_logged):
                # Fallback to anchor close when split/data-basis differs drastically
                anchor_price = anchor_close
                stock_adj_factor = 1.0
            else:
                anchor_price = norm_logged
        else:
            anchor_price = anchor_close
        future_indices = list(range(anchor_pos + 1, len(bar_dates)))

    spy_anchor_close = _bar_close_on_date(spy_bars, anchor_date) if spy_bars is not None else None

    def _horizon_metrics(
        target_price: Optional[float],
        target_date: Optional[date],
        spy_target_price: Optional[float],
        *,
        is_live: bool = False,
    ) -> Dict[str, Any]:
        if target_price is None or target_price <= 0 or anchor_price <= 0:
            return {
                "status": "PENDING",
                "eval_date": None,
                "price_usd": None,
                "stock_return_pct": None,
                "saved_or_missed_pct": None,
                "net_saved_or_missed_pct": None,
                "spy_return_pct": None,
                "vs_spy_pct": None,
                "verdict": "PENDING",
                "net_impact_usd": None,
                "net_impact_eur": None,
                "is_live": False,
            }

        stock_ret_raw = ((target_price - anchor_price) / anchor_price) * 100.0
        saved_raw = -stock_ret_raw
        net_saved_raw = saved_raw - friction_pct

        spy_ret_pct: Optional[float] = None
        vs_spy_pct: Optional[float] = None
        if spy_anchor_close is not None and spy_anchor_close > 0 and spy_target_price is not None and spy_target_price > 0:
            spy_ret_raw = ((spy_target_price - spy_anchor_close) / spy_anchor_close) * 100.0
            spy_ret_pct = round(spy_ret_raw, 2)
            vs_spy_pct = round(-(stock_ret_raw - spy_ret_raw), 2)

        net_impact_usd: Optional[float] = None
        net_impact_eur: Optional[float] = None
        if executed_shares is not None and executed_price_usd is not None and executed_shares > ZERO:
            # Convert target_price back to unadjusted share price basis if stock_adj_factor != 1
            unadj_target = target_price / stock_adj_factor if stock_adj_factor > 0 else target_price
            target_dec = _to_dec(f"{unadj_target:.6f}")
            fee_usd = executed_fee_usd if executed_fee_usd is not None else ZERO
            if target_dec is not None and target_dec > ZERO:
                impact_usd_dec = _q((executed_price_usd - target_dec) * executed_shares - fee_usd, CENT)
                net_impact_usd = float(impact_usd_dec)
                if executed_net_proceeds_eur is not None and eval_fx_rate is not None and eval_fx_rate > ZERO:
                    held_eur_dec = (target_dec * executed_shares) / eval_fx_rate
                    impact_eur_dec = _q(executed_net_proceeds_eur - held_eur_dec, CENT)
                    net_impact_eur = float(impact_eur_dec)

        return {
            "status": "EVALUATED",
            "eval_date": target_date.isoformat() if target_date is not None else None,
            "price_usd": round(target_price / stock_adj_factor if stock_adj_factor > 0 else target_price, 4),
            "stock_return_pct": round(stock_ret_raw, 2),
            "saved_or_missed_pct": round(saved_raw, 2),
            "net_saved_or_missed_pct": round(net_saved_raw, 2),
            "spy_return_pct": spy_ret_pct,
            "vs_spy_pct": vs_spy_pct,
            "verdict": _classify_verdict(saved_raw),
            "net_impact_usd": net_impact_usd,
            "net_impact_eur": net_impact_eur,
            "is_live": is_live,
        }

    horizons: Dict[str, Dict[str, Any]] = {}
    for label, n_sessions in HORIZON_SESSIONS:
        if len(future_indices) >= n_sessions:
            t_idx = future_indices[n_sessions - 1]
            t_close = _adjusted_bar_value(df, t_idx, "Close")
            t_date = bar_dates[t_idx]
            spy_t = _bar_close_on_date(spy_bars, t_date) if spy_bars is not None else None
            horizons[label] = _horizon_metrics(t_close, t_date, spy_t)
        else:
            horizons[label] = _horizon_metrics(None, None, None)

    # Current (To Today): prefer live quote when supplied and valid, else latest completed close after anchor.
    # Live quotes are already on today's post-split/post-dividend basis, so never multiply by stock_adj_factor.
    if live_price_usd is not None and live_price_usd > 0:
        cur_price = float(live_price_usd)
        cur_date = bar_dates[-1] if bar_dates else signal_date
        cur_spy = float(live_spy_price) if (live_spy_price is not None and live_spy_price > 0) else (
            _bar_close_on_date(spy_bars, cur_date) if spy_bars is not None else None
        )
        horizons["current"] = _horizon_metrics(cur_price, cur_date, cur_spy, is_live=True)
    elif future_indices:
        last_idx = future_indices[-1]
        last_close = _adjusted_bar_value(df, last_idx, "Close")
        last_date = bar_dates[last_idx]
        spy_last = _bar_close_on_date(spy_bars, last_date) if spy_bars is not None else None
        horizons["current"] = _horizon_metrics(last_close, last_date, spy_last, is_live=False)
    else:
        horizons["current"] = _horizon_metrics(None, None, None)

    # Post-sell path excursions across all post-sell bars (+ live price if present)
    highs: List[float] = []
    lows: List[float] = []
    for idx in future_indices:
        h_val = _adjusted_bar_value(df, idx, "High") if "High" in df.columns else _adjusted_bar_value(df, idx, "Close")
        l_val = _adjusted_bar_value(df, idx, "Low") if "Low" in df.columns else _adjusted_bar_value(df, idx, "Close")
        if h_val is not None and h_val > 0:
            highs.append(h_val)
        if l_val is not None and l_val > 0:
            lows.append(l_val)
    if live_price_usd is not None and live_price_usd > 0:
        lv = float(live_price_usd)
        highs.append(lv)
        lows.append(lv)

    max_drop_avoided_pct = round(-((min(lows) - anchor_price) / anchor_price) * 100.0, 2) if lows else None
    max_upside_missed_pct = round(((max(highs) - anchor_price) / anchor_price) * 100.0, 2) if highs else None

    return "ok", {
        "anchor_date": anchor_date.isoformat(),
        "anchor_price_usd": round(anchor_price / stock_adj_factor if stock_adj_factor > 0 else anchor_price, 4),
        "sessions_elapsed": len(future_indices),
        "horizons": horizons,
        "max_drop_avoided_pct": max_drop_avoided_pct,
        "max_upside_missed_pct": max_upside_missed_pct,
    }


def _find_reentry_buy(
    ticker: str,
    sell_dt: datetime,
    sell_price_usd: float,
    buy_trades_by_ticker: Dict[str, List[Tuple[datetime, Dict[str, Any]]]],
) -> Optional[Dict[str, Any]]:
    """Finds the earliest subsequent BUY of `ticker` after `sell_dt`."""
    buys = buy_trades_by_ticker.get(ticker) or []
    for buy_dt, tr in buys:
        if buy_dt > sell_dt:
            buy_px = _safe_float(tr.get("price_usd"))
            diff_pct = (
                round(((buy_px - sell_price_usd) / sell_price_usd) * 100.0, 2)
                if (buy_px is not None and buy_px > 0 and sell_price_usd > 0)
                else None
            )
            return {
                "date": buy_dt.date().isoformat(),
                "price_usd": round(buy_px, 4) if buy_px is not None else None,
                "diff_vs_sell_pct": diff_pct,
                "bought_cheaper": bool(diff_pct is not None and diff_pct < 0.0),
                "trade_id": str(tr.get("trade_id") or ""),
            }
    return None


def _match_followed_sell(
    ticker: str,
    signal_date: date,
    executed_sells_by_ticker: Dict[str, List[Tuple[date, Dict[str, Any]]]],
) -> Optional[Dict[str, Any]]:
    """Matches a Council or Alert sell signal to an executed SELL within FOLLOW_WINDOW_CALENDAR_DAYS."""
    sells = executed_sells_by_ticker.get(ticker) or []
    cutoff = signal_date + timedelta(days=FOLLOW_WINDOW_CALENDAR_DAYS)
    for sell_date, tr in sells:
        if signal_date <= sell_date <= cutoff:
            return tr
    return None


def evaluate_sell_signals(
    *,
    trades: Sequence[Dict[str, Any]],
    decision_log: Sequence[Dict[str, Any]],
    history_provider: Optional[Callable[[str], Any]] = None,
    live_prices: Optional[Dict[str, float]] = None,
    live_fx_rate: Optional[Decimal] = None,
    source_filter: str = "ALL",
    primary_horizon: str = "current",
    limit: int = 100,
) -> Dict[str, Any]:
    """
    Evaluates Executed Sells, Council Sell/Trim Calls, and Alert Sell Triggers against
    actual stock performance if held across +5D, +10D, +20D, +60D, and Current (To Today).
    """
    norm_source = str(source_filter or "ALL").strip().upper()
    if norm_source not in VALID_SOURCES:
        norm_source = "ALL"
    norm_horizon = str(primary_horizon or "current").strip().lower()
    if norm_horizon not in VALID_HORIZONS:
        norm_horizon = "current"
    cap = max(1, min(250, int(limit or 100)))

    provider = history_provider or _default_history_provider
    live_map = {str(k).strip().upper(): float(v) for k, v in (live_prices or {}).items() if _safe_float(v) and float(v) > 0}
    live_spy = live_map.get(BENCHMARK_TICKER)

    bars_cache: Dict[str, Optional[Tuple[Any, List[date]]]] = {}

    def get_bars(symbol: str) -> Optional[Tuple[Any, List[date]]]:
        sym = str(symbol or "").strip().upper()
        if sym not in bars_cache:
            bars_cache[sym] = _final_bars(provider(sym))
        return bars_cache[sym]

    friction_model = _resolve_friction_model(None)
    rt_friction = float(friction_model["us_round_trip_pct"])
    one_way_sell_friction, _, _ = _action_friction_pct("SELL", rt_friction, friction_model=friction_model)

    # Index executed BUY and SELL trades chronologically for cross-linking & re-entry detection
    buy_trades_by_ticker: Dict[str, List[Tuple[datetime, Dict[str, Any]]]] = {}
    exec_sells_by_ticker: Dict[str, List[Tuple[date, Dict[str, Any]]]] = {}
    exec_sell_records: List[Tuple[datetime, Dict[str, Any]]] = []

    for tr in trades or []:
        if not isinstance(tr, dict):
            continue
        sym = str(tr.get("ticker") or "").strip().upper()
        side = str(tr.get("side") or "").strip().upper()
        dt = _parse_entry_datetime_ny(tr.get("executed_at_utc"))
        if not sym or dt is None:
            continue
        if side == "BUY":
            buy_trades_by_ticker.setdefault(sym, []).append((dt, tr))
        elif side == "SELL":
            exec_sells_by_ticker.setdefault(sym, []).append((dt.date(), tr))
            exec_sell_records.append((dt, tr))

    for sym in buy_trades_by_ticker:
        buy_trades_by_ticker[sym].sort(key=lambda pair: pair[0])
    for sym in exec_sells_by_ticker:
        exec_sells_by_ticker[sym].sort(key=lambda pair: pair[0])
    exec_sell_records.sort(key=lambda pair: pair[0], reverse=True)

    spy_bars = get_bars(BENCHMARK_TICKER)
    all_signals: List[Dict[str, Any]] = []
    skipped_no_history = 0

    # 1. EXECUTED_SELL stream from trade_journal
    if norm_source in ("ALL", "EXECUTED_SELL"):
        for dt, tr in exec_sell_records:
            sym = str(tr["ticker"]).strip().upper()
            bars = get_bars(sym)
            sell_px_dec = _to_dec(tr.get("price_usd"))
            shares_dec = _to_dec(tr.get("shares"))
            fx_dec = _to_dec(tr.get("eurusd_rate"))
            if sell_px_dec is None or sell_px_dec <= ZERO or shares_dec is None or shares_dec <= ZERO:
                continue

            fee_usd_dec = ZERO
            fee_eur_dec = ZERO
            if tr.get("fee") is not None:
                fee_val = _to_dec(tr.get("fee")) or ZERO
                fee_ccy = str(tr.get("fee_currency") or "EUR").strip().upper()
                if fee_ccy == "USD":
                    fee_usd_dec = fee_val
                    fee_eur_dec = (fee_val / fx_dec) if (fx_dec and fx_dec > ZERO) else ZERO
                else:
                    fee_eur_dec = fee_val
                    fee_usd_dec = (fee_val * fx_dec) if (fx_dec and fx_dec > ZERO) else ZERO

            gross_usd = shares_dec * sell_px_dec
            fee_pct = float((fee_usd_dec / gross_usd) * HUNDRED) if gross_usd > ZERO else 0.0
            net_proceeds_eur = (
                ((gross_usd / fx_dec) - fee_eur_dec) if (fx_dec and fx_dec > ZERO) else None
            )
            eval_fx = live_fx_rate if (live_fx_rate is not None and live_fx_rate > ZERO) else fx_dec

            if bars is None:
                skipped_no_history += 1
                continue
            df, bar_dates = bars
            status, ev = _evaluate_multi_horizon(
                df=df,
                bar_dates=bar_dates,
                spy_bars=spy_bars,
                signal_date=dt.date(),
                logged_price_usd=float(sell_px_dec),
                live_price_usd=live_map.get(sym),
                live_spy_price=live_spy,
                friction_pct=fee_pct,
                executed_shares=shares_dec,
                executed_price_usd=sell_px_dec,
                executed_fee_usd=fee_usd_dec,
                executed_net_proceeds_eur=net_proceeds_eur,
                eval_fx_rate=eval_fx,
            )
            if status != "ok" or ev is None:
                continue

            reentry = _find_reentry_buy(sym, dt, float(sell_px_dec), buy_trades_by_ticker)
            realized_eur = _safe_float(tr.get("realized_pnl_eur"))
            all_signals.append({
                "signal_id": f"exec:{tr.get('trade_id')}",
                "source": "EXECUTED_SELL",
                "date": dt.date().isoformat(),
                "timestamp_utc": str(tr.get("executed_at_utc") or ""),
                "ticker": sym,
                "action": "SELL",
                "rule_or_label": "Executed Broker Sell",
                "execution_status": "EXECUTED",
                "linked_trade_id": str(tr.get("trade_id") or ""),
                "shares": float(shares_dec),
                "sell_price_usd": float(sell_px_dec),
                "realized_pnl_eur": round(realized_eur, 2) if realized_eur is not None else None,
                "note": tr.get("note"),
                "reentry": reentry,
                **ev,
            })

    # 2. COUNCIL_SELL stream from decision_log (non-alert recommendations)
    if norm_source in ("ALL", "COUNCIL_SELL"):
        council_entries, _, _, _ = scored_decisions(list(decision_log or []))
        for item in reversed(council_entries):
            action = _extract_action_from_entry(item)
            if action not in SELL_ACTIONS:
                continue
            sym = _extract_ticker_from_entry(item)
            dt = _parse_entry_datetime_ny(_entry_timestamp(item))
            if not sym or dt is None:
                continue
            bars = get_bars(sym)
            if bars is None:
                skipped_no_history += 1
                continue
            votes = item.get("votes") if isinstance(item.get("votes"), dict) else {}
            logged_px = _safe_float(
                item.get("price") or item.get("price_at_eval") or item.get("entry_price") or votes.get("price")
            )
            df, bar_dates = bars
            status, ev = _evaluate_multi_horizon(
                df=df,
                bar_dates=bar_dates,
                spy_bars=spy_bars,
                signal_date=dt.date(),
                logged_price_usd=logged_px,
                live_price_usd=live_map.get(sym),
                live_spy_price=live_spy,
                friction_pct=one_way_sell_friction,
            )
            if status != "ok" or ev is None:
                continue

            matched = _match_followed_sell(sym, dt.date(), exec_sells_by_ticker)
            reentry = None
            if matched is not None:
                m_dt = _parse_entry_datetime_ny(matched.get("executed_at_utc"))
                m_px = _safe_float(matched.get("price_usd"))
                if m_dt is not None and m_px is not None:
                    reentry = _find_reentry_buy(sym, m_dt, m_px, buy_trades_by_ticker)

            all_signals.append({
                "signal_id": f"council:{dt.date().isoformat()}:{sym}:{action}",
                "source": "COUNCIL_SELL",
                "date": dt.date().isoformat(),
                "timestamp_utc": str(_entry_timestamp(item) or ""),
                "ticker": sym,
                "action": action,
                "rule_or_label": f"Council {action}",
                "execution_status": "FOLLOWED" if matched is not None else "IGNORED",
                "linked_trade_id": str(matched.get("trade_id") or "") if matched is not None else None,
                "shares": None,
                "sell_price_usd": ev["anchor_price_usd"],
                "realized_pnl_eur": None,
                "note": str(item.get("action_proposed") or "")[:200] or None,
                "reentry": reentry,
                **ev,
            })

    # 3. ALERT_SELL stream from decision_log (ALERT_FIRED defensive events)
    if norm_source in ("ALL", "ALERT_SELL"):
        raw_alerts = [
            e for e in _flatten_decision_entries(list(decision_log or []))
            if _is_alert_decision_entry(e)
        ]
        raw_alerts.sort(key=lambda e: _sort_key_utc(_entry_timestamp(e)))
        seen_alerts: set = set()
        deduped_alerts: List[Dict[str, Any]] = []
        for e in raw_alerts:
            sym = _extract_ticker_from_entry(e)
            action = _extract_action_from_entry(e)
            if not sym or action not in SELL_ACTIONS:
                continue
            dt = _parse_entry_datetime_ny(_entry_timestamp(e))
            rk = _alert_rule_group_key(e)
            dk = (dt.date().isoformat() if dt else "", sym, rk)
            if dk in seen_alerts:
                continue
            seen_alerts.add(dk)
            deduped_alerts.append(e)

        for item in reversed(deduped_alerts):
            sym = _extract_ticker_from_entry(item)
            action = _extract_action_from_entry(item)
            dt = _parse_entry_datetime_ny(_entry_timestamp(item))
            if not sym or dt is None:
                continue
            bars = get_bars(sym)
            if bars is None:
                skipped_no_history += 1
                continue
            votes = item.get("votes") if isinstance(item.get("votes"), dict) else {}
            is_rot = str(votes.get("alert_source") or "").strip().lower() == "sector_rotation"
            logged_px = None if is_rot else _safe_float(
                item.get("price") or item.get("entry_price") or votes.get("price")
            )
            df, bar_dates = bars
            status, ev = _evaluate_multi_horizon(
                df=df,
                bar_dates=bar_dates,
                spy_bars=spy_bars,
                signal_date=dt.date(),
                logged_price_usd=logged_px,
                live_price_usd=live_map.get(sym),
                live_spy_price=live_spy,
                friction_pct=one_way_sell_friction,
            )
            if status != "ok" or ev is None:
                continue

            rk = _alert_rule_group_key(item)
            label = str(votes.get("label") or rk)
            matched = _match_followed_sell(sym, dt.date(), exec_sells_by_ticker)
            reentry = None
            if matched is not None:
                m_dt = _parse_entry_datetime_ny(matched.get("executed_at_utc"))
                m_px = _safe_float(matched.get("price_usd"))
                if m_dt is not None and m_px is not None:
                    reentry = _find_reentry_buy(sym, m_dt, m_px, buy_trades_by_ticker)

            all_signals.append({
                "signal_id": f"alert:{dt.date().isoformat()}:{sym}:{rk}",
                "source": "ALERT_SELL",
                "date": dt.date().isoformat(),
                "timestamp_utc": str(_entry_timestamp(item) or ""),
                "ticker": sym,
                "action": action,
                "rule_or_label": label,
                "rule_key": rk,
                "execution_status": "FOLLOWED" if matched is not None else "IGNORED",
                "linked_trade_id": str(matched.get("trade_id") or "") if matched is not None else None,
                "shares": None,
                "sell_price_usd": ev["anchor_price_usd"],
                "realized_pnl_eur": None,
                "note": None,
                "reentry": reentry,
                **ev,
            })

    # Sort newest first and cap
    all_signals.sort(key=lambda s: (s["date"], s["timestamp_utc"], s["ticker"]), reverse=True)
    capped_signals = all_signals[:cap]

    def _summarize_group(items: Sequence[Dict[str, Any]], horizon_key: str) -> Dict[str, Any]:
        evaluated_items = [
            it for it in items
            if it["horizons"].get(horizon_key, {}).get("status") == "EVALUATED"
        ]
        n = len(evaluated_items)
        good = sum(1 for it in evaluated_items if it["horizons"][horizon_key]["verdict"] == "GOOD_SELL")
        missed = sum(1 for it in evaluated_items if it["horizons"][horizon_key]["verdict"] == "MISSED_UPSIDE")
        neutral = sum(1 for it in evaluated_items if it["horizons"][horizon_key]["verdict"] == "NEUTRAL")
        pending = len(items) - n

        saved_vals = [it["horizons"][horizon_key]["saved_or_missed_pct"] for it in evaluated_items if it["horizons"][horizon_key]["saved_or_missed_pct"] is not None]
        net_saved_vals = [it["horizons"][horizon_key]["net_saved_or_missed_pct"] for it in evaluated_items if it["horizons"][horizon_key]["net_saved_or_missed_pct"] is not None]
        vs_spy_vals = [it["horizons"][horizon_key]["vs_spy_pct"] for it in evaluated_items if it["horizons"][horizon_key]["vs_spy_pct"] is not None]
        drop_vals = [it["max_drop_avoided_pct"] for it in evaluated_items if it.get("max_drop_avoided_pct") is not None]
        up_vals = [it["max_upside_missed_pct"] for it in evaluated_items if it.get("max_upside_missed_pct") is not None]

        # Exact Decimal sum for executed sell dollar/euro impact
        impact_usd_vals = [
            _to_dec(it["horizons"][horizon_key]["net_impact_usd"])
            for it in evaluated_items
            if it["source"] == "EXECUTED_SELL" and it["horizons"][horizon_key].get("net_impact_usd") is not None
        ]
        impact_eur_vals = [
            _to_dec(it["horizons"][horizon_key]["net_impact_eur"])
            for it in evaluated_items
            if it["source"] == "EXECUTED_SELL" and it["horizons"][horizon_key].get("net_impact_eur") is not None
        ]
        total_impact_usd = float(_q(sum((v for v in impact_usd_vals if v is not None), ZERO), CENT)) if impact_usd_vals else None
        total_impact_eur = float(_q(sum((v for v in impact_eur_vals if v is not None), ZERO), CENT)) if impact_eur_vals else None

        return {
            "total_signals": len(items),
            "evaluated_count": n,
            "pending_count": pending,
            "good_sell_count": good,
            "missed_upside_count": missed,
            "neutral_count": neutral,
            "good_sell_rate_pct": round((good / n) * 100.0, 1) if n else None,
            "missed_upside_rate_pct": round((missed / n) * 100.0, 1) if n else None,
            "avg_saved_or_missed_pct": round(sum(saved_vals) / len(saved_vals), 2) if saved_vals else None,
            "avg_net_saved_or_missed_pct": round(sum(net_saved_vals) / len(net_saved_vals), 2) if net_saved_vals else None,
            "avg_vs_spy_pct": round(sum(vs_spy_vals) / len(vs_spy_vals), 2) if vs_spy_vals else None,
            "avg_max_drop_avoided_pct": round(sum(drop_vals) / len(drop_vals), 2) if drop_vals else None,
            "avg_max_upside_missed_pct": round(sum(up_vals) / len(up_vals), 2) if up_vals else None,
            "executed_net_impact_usd": total_impact_usd,
            "executed_net_impact_eur": total_impact_eur,
        }

    by_horizon = {h: _summarize_group(capped_signals, h) for h in ("5d", "10d", "20d", "60d", "current")}
    by_source = {
        src: _summarize_group([s for s in capped_signals if s["source"] == src], norm_horizon)
        for src in ("EXECUTED_SELL", "COUNCIL_SELL", "ALERT_SELL")
    }
    followed_items = [s for s in capped_signals if s["execution_status"] == "FOLLOWED"]
    ignored_items = [s for s in capped_signals if s["execution_status"] == "IGNORED"]
    followed_vs_ignored_by_horizon = {
        h: {
            "followed": _summarize_group(followed_items, h),
            "ignored": _summarize_group(ignored_items, h),
        }
        for h in ("5d", "10d", "20d", "60d", "current")
    }
    followed_vs_ignored = followed_vs_ignored_by_horizon[norm_horizon]

    return {
        "status": "ready",
        "source_filter": norm_source,
        "primary_horizon": norm_horizon,
        "total_matched": len(all_signals),
        "returned_count": len(capped_signals),
        "skipped_no_history": skipped_no_history,
        "summary": by_horizon[norm_horizon],
        "by_horizon": by_horizon,
        "by_source": by_source,
        "followed_vs_ignored": followed_vs_ignored,
        "followed_vs_ignored_by_horizon": followed_vs_ignored_by_horizon,
        "signals": capped_signals,
    }


def summarize_sell_signals_for_review(
    *,
    trades: Sequence[Dict[str, Any]],
    decision_log: Sequence[Dict[str, Any]],
    history_provider: Optional[Callable[[str], Any]] = None,
    live_prices: Optional[Dict[str, float]] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """
    Strictly balance-redacted Sell-vs-Hold evidence summary for the Post-Close Daily Review Engine.
    Contains ONLY percentages, counts, and signal/rule names — zero dollar/euro amounts,
    zero share counts, zero account balances, zero trade notes, and zero trade IDs.
    """
    full = evaluate_sell_signals(
        trades=trades,
        decision_log=decision_log,
        history_provider=history_provider,
        live_prices=live_prices,
        live_fx_rate=None,
        source_filter="ALL",
        primary_horizon="20d",
        limit=limit,
    )

    def _redact_summary(s: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "total_signals": s["total_signals"],
            "evaluated_count": s["evaluated_count"],
            "good_sell_count": s["good_sell_count"],
            "missed_upside_count": s["missed_upside_count"],
            "good_sell_rate_pct": s["good_sell_rate_pct"],
            "missed_upside_rate_pct": s["missed_upside_rate_pct"],
            "avg_saved_or_missed_pct": s["avg_saved_or_missed_pct"],
            "avg_vs_spy_pct": s["avg_vs_spy_pct"],
            "avg_max_drop_avoided_pct": s["avg_max_drop_avoided_pct"],
            "avg_max_upside_missed_pct": s["avg_max_upside_missed_pct"],
        }

    # Aggregate premature sells by rule/label (percentage-only; only include buckets with actual missed upside)
    rule_buckets: Dict[str, List[float]] = {}
    ticker_buckets: Dict[str, List[float]] = {}
    for sig in full["signals"]:
        h_data = sig["horizons"].get("current") or {}
        if h_data.get("status") != "EVALUATED" or h_data.get("saved_or_missed_pct") is None:
            continue
        val = float(h_data["saved_or_missed_pct"])
        rk = str(sig.get("rule_key") or sig.get("rule_or_label") or sig["source"])[:120]
        rule_buckets.setdefault(rk, []).append(val)
        ticker_buckets.setdefault(sig["ticker"], []).append(val)

    premature_rules = sorted(
        (
            row for row in (
                {
                    "rule": rk,
                    "count": len(vals),
                    "avg_saved_or_missed_pct": round(sum(vals) / len(vals), 2),
                    "missed_upside_count": sum(1 for v in vals if v < -NEUTRAL_BAND_PCT),
                }
                for rk, vals in rule_buckets.items()
            )
            if row["missed_upside_count"] > 0
        ),
        key=lambda row: row["avg_saved_or_missed_pct"],
    )[:5]

    premature_tickers = sorted(
        (
            row for row in (
                {
                    "ticker": sym,
                    "count": len(vals),
                    "avg_saved_or_missed_pct": round(sum(vals) / len(vals), 2),
                    "missed_upside_count": sum(1 for v in vals if v < -NEUTRAL_BAND_PCT),
                }
                for sym, vals in ticker_buckets.items()
            )
            if row["missed_upside_count"] > 0
        ),
        key=lambda row: row["avg_saved_or_missed_pct"],
    )[:5]

    return {
        "redacted": True,
        "methodology": (
            "Absolute post-sell verdicts (+/-0.5% neutral band; positive saved_or_missed_pct = stock fell / good sell, "
            "negative = stock rallied / missed upside). avg_vs_spy_pct is sell alpha = -(stock_ret - spy_ret) so positive = "
            "sell beat SPY (opposite sign of backtest_summary.avg_vs_spy_5d_pct). by_horizon pools EXECUTED_SELL, COUNCIL_SELL, "
            "and ALERT_SELL; use by_source_20d for distinct-stream counts."
        ),
        "by_horizon": {h: _redact_summary(full["by_horizon"][h]) for h in ("5d", "20d", "current")},
        "by_source_20d": {src: _redact_summary(full["by_source"][src]) for src in ("EXECUTED_SELL", "COUNCIL_SELL", "ALERT_SELL")},
        "followed_vs_ignored_20d": {
            "followed": _redact_summary(full["followed_vs_ignored"]["followed"]),
            "ignored": _redact_summary(full["followed_vs_ignored"]["ignored"]),
        },
        "top_premature_rules_current": premature_rules,
        "top_premature_tickers_current": premature_tickers,
    }
