"""Deterministic tests for Phase 4.1 read-only Entry Opportunity Planner (python/entry_planner.py).

Synthetic fixtures only. Zero network calls, zero disk writes, zero production DB access.
"""

from __future__ import annotations

import copy
import builtins
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import os
import socket
import sys
import unittest
from unittest.mock import patch

import pandas as pd

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_PY_DIR = os.path.join(_REPO_ROOT, "python")
if _PY_DIR not in sys.path:
    sys.path.insert(0, _PY_DIR)
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

import broker_fees  # noqa: E402
import decision_backtester as dbt  # noqa: E402
import entry_planner as ep  # noqa: E402
import fetch_stocks  # noqa: E402
import sec_edgar  # noqa: E402
import web_server  # noqa: E402

AFTER_CLOSE = "2026-06-01T21:00:00Z"
OBS_NOW = "2026-06-05T15:30:00Z"
NOW_DT = datetime(2026, 6, 5, 15, 31, tzinfo=timezone.utc)
FLAT = (120.0, 121.0, 119.0, 120.0)


def _dates(count: int, start: date = date(2026, 6, 1)) -> list[date]:
    out: list[date] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def _bars(ohlc, pad_to: int = 0, **extra):
    rows = list(ohlc) + [(ohlc[-1][3],) * 4] * max(0, pad_to - len(ohlc))
    df = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close"], index=pd.to_datetime(_dates(len(rows))))
    for name, by_pos in extra.items():
        df[name.replace("_", " ")] = [by_pos.get(i, 0.0) for i in range(len(rows))]
    return df


def _call_row(
    levels,
    op=">=",
    spot="124",
    action="BUY",
    ticker="ACME",
    row_id=10,
    condition="CONDITIONAL",
    state="AWAITING_TRIGGER",
    text="BUY ACME above $130, stop $118, target $154",
    ts=AFTER_CLOSE,
    regime="BULL_QUIET",
    vix=15.0,
    active_vetoes=None,
    council_halted=False,
    session_id="s-1",
):
    votes = {
        "source": "chat_recommendation",
        "price": spot,
        "levels": levels,
        "trigger_op": op,
        "price_condition": condition,
        "trigger_state": state,
        "text_truncated": False,
        "regime": regime,
        "vix_at_eval": vix,
        "active_vetoes": [] if active_vetoes is None else list(active_vetoes),
    }
    if council_halted:
        votes["council_halted"] = True
    return {
        "id": row_id,
        "session_id": session_id,
        "ticker": ticker,
        "action_proposed": action,
        "decision_outcome": "RECOMMENDED",
        "timestamp": ts,
        "votes": votes,
        "transcript_text": text,
    }


def _live_state(tickers, status="OPEN"):
    return {
        "status": status,
        "_meta": {"timestamp_utc": OBS_NOW},
        "tickers": tickers,
    }


def _live_row(ticker="ACME", price=131.5, validity="VALID", freshness="CURRENT", obs=OBS_NOW, **extra):
    row = {
        "ticker": ticker,
        "price": price,
        "regular_close": price,
        "price_validity": validity,
        "freshness": freshness,
        "observation_time": obs,
        "price_source": "BATCH_QUOTE",
        "vwap": 130.5,
        "distance_from_vwap": 0.77,
        "atr": 10.0,
        "atr_percent": 7.60,
        "rvol": 1.6,
        "rvol_measured": True,
        "rsi": 55.0,
        "trend": "UP",
        "score": 4,
    }
    row.update(extra)
    return row


def _analytics(regime="BULL_QUIET", vix=15.0, vvix=90.0, global_vetoes=None, size_cap=1.0, blocked_setups=None, hours_away=72.0,
               spy_posture="LONG_GAMMA", spy_gex=1.5, unknown_inputs=()):
    return {
        "regime": {
            "volatility_state": regime,
            "vix": vix,
            "vvix": vvix,
            "spy_dealer_posture": spy_posture,
            "spy_net_gex": spy_gex,
            "strategy_permissibility": {
                "Momentum_Breakouts": True,
                "Episodic_Pivots": True,
                "Long_Pullback_Continuations": True,
                "Mean_Reversion": True,
                "Short_Pullback_Continuations": False,
            },
        },
        "global_vetoes": list(global_vetoes or []),
        "new_buy_limits": {
            "size_cap": size_cap,
            "binding_rule": "A-3" if size_cap < 1.0 or blocked_setups else None,
            "blocked_setups": list(blocked_setups or []),
            "unknown_inputs": list(unknown_inputs),
        },
        "macro_calendar": {
            "shield_active": hours_away <= 48.0,
            "next_event": {"name": "CPI", "hours_away": hours_away},
        },
        "positions": [],
        "portfolio_risk": {"available": False},
    }


def _run(rows, bars_map=None, live_state=None, analytics=None, **kw):
    frames = bars_map or {"ACME": _bars([FLAT, (128, 133, 127, 132)], 10), "SPY": _bars([(500,) * 4], 10)}
    ls = live_state if live_state is not None else _live_state([_live_row()])
    ab = analytics if analytics is not None else _analytics()
    kw.setdefault("sec_cache", {"tickers": {"ACME": {"cached_at": NOW_DT.timestamp(), "result": {"filings": []}}}})
    kw.setdefault("spy_gamma_fetched_at", NOW_DT.timestamp() - 60)
    kw.setdefault("spy_gamma_max_age_sec", fetch_stocks.GEX_REFRESH_TTL_SECONDS)
    with patch.object(ep, "get_nordea_level", return_value=kw.pop("nordea_level", 1)):
        return ep.evaluate_entry_opportunities(
            rows if isinstance(rows, list) else [rows],
            live_state=ls,
            analytics_bundle=ab,
            history_provider=lambda s: frames.get(s),
            now_utc=NOW_DT,
            **kw,
        )


class TestStateMachineAndGates(unittest.TestCase):
    def test_trigger_confirmed_with_target_and_exact_decimal_rr(self):
        row = _call_row({"trigger": "130", "stop": "118", "target": "154"})
        res = _run(row)
        c = res["candidates"][0]
        self.assertEqual(c["planner_state"], "TRIGGER_CONFIRMED")
        self.assertEqual(c["quote_mode"], "LIVE_RTH")
        self.assertEqual(c["gate_overlay"]["status"], "CLEAR")
        # Drift vs trigger 130: +1.50 / 130 = +1.15%
        self.assertEqual(c["drift"]["vs_trigger"]["delta_usd"], Decimal("1.5000"))
        self.assertEqual(c["drift"]["vs_trigger"]["delta_pct"], Decimal("1.15"))
        # Risk = 131.5 - 118 = 13.5; Reward = 154 - 131.5 = 22.5; Gross R:R = 1.67
        rr = c["risk_reward"]
        self.assertEqual(rr["rr_status"], "OK")
        self.assertEqual(rr["risk_usd"], Decimal("13.5000"))
        self.assertEqual(rr["reward_usd"], Decimal("22.5000"))
        self.assertEqual(rr["rr_curr"], Decimal("1.67"))
        self.assertEqual(rr["rr_orig"], Decimal("2.00"))  # (154 - 130) / (130 - 118)
        self.assertEqual(rr["rr_delta"], Decimal("-0.33"))
        self.assertTrue(rr["clears_friction_hurdle"])
        self.assertIsNotNone(rr["rr_net"])
        self.assertLess(rr["rr_net"], rr["rr_curr"])

    def test_trigger_not_reached_stays_not_reached_under_active_veto(self):
        # Owner-critical orthogonal check: transient macro/VWAP gate must NOT mark unreached setup INVALIDATED.
        row = _call_row({"trigger": "130", "stop": "118", "target": "154"}, text="BUY ACME above $130, stop $118, target $154")
        bars = {"ACME": _bars([FLAT, FLAT, FLAT], 5), "SPY": _bars([(500,) * 4], 5)}
        vetoed = _analytics(
            global_vetoes=[{"rule_id": "ENH_72", "action": "BLOCK", "reason": "VIX > 20"}],
            hours_away=12.0,
        )
        res = _run(row, bars_map=bars, live_state=_live_state([_live_row(price=125.0, vwap=126.0, distance_from_vwap=-0.79)]), analytics=vetoed)
        c = res["candidates"][0]
        self.assertEqual(c["planner_state"], "TRIGGER_NOT_REACHED")
        self.assertEqual(c["gate_overlay"]["status"], "BLOCKED_BY_GATE")
        gate_ids = {g["rule_id"] for g in c["gate_overlay"]["active_gates"]}
        self.assertIn("ENH_72", gate_ids)
        self.assertIn("ENH_47", gate_ids)
        self.assertIn("BELOW_VWAP_ENH_87", c["advisory_warnings"])
        self.assertTrue(c["gate_overlay"]["exemption_check_required"])

    def test_stop_level_crossed_before_reach_remains_advisory_warning(self):
        row = _call_row({"trigger": "130", "stop": "118", "target": "154"})
        bars = {
            "ACME": _bars([FLAT, (119, 120, 116, 119), (128, 131, 127, 130)], 10),
            "SPY": _bars([(500,) * 4], 10),
        }
        res = _run(row, bars_map=bars, live_state=_live_state([_live_row(price=131.0)]))
        c = res["candidates"][0]
        self.assertEqual(c["planner_state"], "TRIGGER_CONFIRMED")
        self.assertTrue(c["stop_level_crossed_before_reach"])
        self.assertIn("STOP_LEVEL_CROSSED_BEFORE_REACH", c["advisory_warnings"])
        self.assertIn("Advisory: stop was crossed", c["plain_summary"])

    def test_awaiting_close_and_extended_hours_unconfirmed(self):
        row = _call_row({"trigger": "130", "stop": "118"}, text="BUY ACME if it closes above $130, stop $118")
        bars = {"ACME": _bars([FLAT, FLAT], 5), "SPY": _bars([(500,) * 4], 5)}
        rth = _run(row, bars_map=bars, live_state=_live_state([_live_row(price=131.0)], status="OPEN"))
        self.assertEqual(rth["candidates"][0]["planner_state"], "TRIGGER_REACHED_UNCONFIRMED")
        self.assertIn("NEEDS_CLOSE_OPEN_SESSION", rth["candidates"][0]["reason_codes"])

        ext = _run(
            _call_row({"trigger": "130", "stop": "118"}, text="BUY ACME above $130, stop $118"),
            bars_map=bars,
            live_state=_live_state([_live_row(price=131.0)], status="AFTER-HOURS"),
        )
        self.assertEqual(ext["candidates"][0]["planner_state"], "TRIGGER_REACHED_UNCONFIRMED")
        self.assertIn("OFF_HOURS_PRINT_NORDEA_BLACKOUT", ext["candidates"][0]["reason_codes"])

    def test_market_closed_reference_never_confirms_unclosed_live_touch(self):
        row = _call_row({"trigger": "130", "stop": "118"}, text="BUY ACME above $130, stop $118")
        bars = {"ACME": _bars([FLAT, FLAT], 5), "SPY": _bars([(500,) * 4], 5)}
        closed_ls = _live_state([_live_row(price=131.0, freshness="HISTORICAL", obs=None)], status="CLOSED")
        res = _run(row, bars_map=bars, live_state=closed_ls)
        c = res["candidates"][0]
        self.assertEqual(c["quote_mode"], "MARKET_CLOSED_REFERENCE")
        self.assertEqual(c["planner_state"], "TRIGGER_REACHED_UNCONFIRMED")
        self.assertIn("MARKET_CLOSED_REFERENCE", c["reason_codes"])

    def test_stale_and_invalidated_states(self):
        # Cap exceeded + regime shift -> POTENTIALLY_STALE
        row_cap = _call_row({"trigger": "130", "max_price": "134", "stop": "118", "target": "160"})
        res_cap = _run(row_cap, live_state=_live_state([_live_row(price=136.0)]), analytics=_analytics(regime="BULL_VOLATILE"))
        self.assertEqual(res_cap["candidates"][0]["planner_state"], "POTENTIALLY_STALE")
        self.assertIn("PRICE_CAP_EXCEEDED", res_cap["candidates"][0]["reason_codes"])
        self.assertIn("REGIME_CHANGED", res_cap["candidates"][0]["reason_codes"])

        # Live stop distance > 1.5x ATR -> POTENTIALLY_STALE (ENH_119)
        row_wide = _call_row({"trigger": "130", "stop": "118", "target": "154"})
        res_wide = _run(row_wide, live_state=_live_state([_live_row(price=131.5, atr=4.0)]))
        self.assertEqual(res_wide["candidates"][0]["planner_state"], "POTENTIALLY_STALE")
        self.assertIn("STOP_DISTANCE_EXCEEDS_ENH_119", res_wide["candidates"][0]["reason_codes"])
        self.assertTrue(res_wide["candidates"][0]["risk_reward"]["enh_119_stop_exceeded"])

        # Live stop breach -> INVALIDATED (even on a sharp -35% overnight gap — NOT quarantined!)
        row_gap = _call_row({"trigger": "130", "stop": "118", "target": "154"})
        res_gap = _run(row_gap, live_state=_live_state([_live_row(price=84.5)]))
        self.assertEqual(res_gap["candidates"][0]["planner_state"], "INVALIDATED")
        self.assertIn("STOP_BREACHED_LIVE", res_gap["candidates"][0]["reason_codes"])

        # Superseded by defensive SELL -> INVALIDATED
        sell_later = {
            "id": 11, "session_id": "s-2", "ticker": "ACME", "action_proposed": "SELL",
            "decision_outcome": "RECOMMENDED", "timestamp": "2026-06-03T15:00:00Z",
            "votes": {"source": "chat_recommendation"}, "transcript_text": "SELL ACME",
        }
        res_sup = _run([row_gap, sell_later])
        self.assertEqual(res_sup["candidates"][0]["planner_state"], "INVALIDATED")
        self.assertIn("SUPERSEDED_BY_DEFENSIVE_CALL", res_sup["candidates"][0]["reason_codes"])

    def test_missing_target_missing_stop_target_exceeded_and_atr_zero_guard(self):
        # Missing target: never fabricate from Fib
        no_tgt = _call_row({"trigger": "130", "stop": "118"})
        c_nt = _run(no_tgt, live_state=_live_state([_live_row(price=131.0, atr=0.0, fib_forecast={"t1_100": 200.0})]))["candidates"][0]
        self.assertEqual(c_nt["risk_reward"]["rr_status"], "NO_TARGET_STATED")
        self.assertIsNone(c_nt["risk_reward"]["rr_curr"])
        self.assertFalse(c_nt["risk_reward"]["enh_119_stop_exceeded"])  # atr=0 guarded!

        # Missing stop
        no_stp = _call_row({"trigger": "130", "target": "154"})
        c_ns = _run(no_stp, live_state=_live_state([_live_row(price=131.0)]))["candidates"][0]
        self.assertEqual(c_ns["risk_reward"]["rr_status"], "NO_STOP_STATED")
        self.assertIsNone(c_ns["risk_reward"]["rr_curr"])

        # Target already exceeded -> POTENTIALLY_STALE
        tgt_hit = _call_row({"trigger": "130", "stop": "118", "target": "140"})
        c_te = _run(tgt_hit, live_state=_live_state([_live_row(price=142.0)]))["candidates"][0]
        self.assertEqual(c_te["planner_state"], "POTENTIALLY_STALE")
        self.assertEqual(c_te["risk_reward"]["rr_status"], "TARGET_ALREADY_EXCEEDED")

    def test_nordea_tiers_and_friction_hurdle(self):
        row = _call_row({"trigger": "130", "stop": "118", "target": "132"})
        c_l1 = _run(row, live_state=_live_state([_live_row(price=131.0)]), nordea_level=1)["candidates"][0]
        c_l4 = _run(row, live_state=_live_state([_live_row(price=131.0)]), nordea_level=4)["candidates"][0]
        self.assertEqual(c_l1["risk_reward"]["friction_round_trip_pct"], Decimal("1.13"))
        self.assertEqual(c_l4["risk_reward"]["friction_round_trip_pct"], Decimal("0.85"))
        # +$1.00 / $131 = +0.76% fails BOTH L1 (1.13%) and L4 (0.85%) friction hurdles
        self.assertFalse(c_l1["risk_reward"]["clears_friction_hurdle"])
        self.assertFalse(c_l4["risk_reward"]["clears_friction_hurdle"])
        self.assertEqual(c_l1["planner_state"], "POTENTIALLY_STALE")
        self.assertIn("BELOW_FRICTION_HURDLE", c_l1["reason_codes"])

    def test_split_adjustment_on_unfiltered_history_divides_levels_and_reached_price(self):
        # 2:1 split on bar index 2 (after call bar index 0): $130 trigger -> $65, $118 stop -> $59, $154 target -> $77
        row = _call_row({"trigger": "130", "stop": "118", "target": "154"})
        half = (60.0, 60.5, 59.5, 60.0)
        bars = {"ACME": _bars([half, (64.0, 66.0, 63.0, 65.5), half], 10, Stock_Splits={2: 2.0}), "SPY": _bars([(500,) * 4], 10)}
        res = _run(row, bars_map=bars, live_state=_live_state([_live_row(price=66.0, atr=5.0)]))
        c = res["candidates"][0]
        self.assertEqual(c["split_factor"], Decimal("2.0000"))
        self.assertEqual(c["adjusted_levels"]["trigger"], Decimal("65.0000"))
        self.assertEqual(c["adjusted_levels"]["stop"], Decimal("59.0000"))
        self.assertEqual(c["adjusted_levels"]["target"], Decimal("77.0000"))
        self.assertEqual(c["reached_price_adj"], Decimal("65.0000"))
        self.assertEqual(c["drift"]["vs_reached"]["delta_usd"], Decimal("1.0000"))
        self.assertEqual(c["planner_state"], "TRIGGER_CONFIRMED")
        self.assertEqual(c["drift"]["vs_trigger"]["delta_usd"], Decimal("1.0000"))

        # Timezone-aware UTC index (as loaded from disk cache) resolves split date in America/New_York
        tz_bars = _bars([half, (64.0, 66.0, 63.0, 65.5), half], 10, Stock_Splits={2: 2.0})
        tz_bars.index = tz_bars.index.tz_localize("UTC")
        res_tz = _run(row, bars_map={"ACME": tz_bars, "SPY": _bars([(500,) * 4], 10)}, live_state=_live_state([_live_row(price=66.0, atr=5.0)]))
        self.assertEqual(res_tz["candidates"][0]["split_factor"], Decimal("2.0000"))

    def test_unreached_limit_and_pre_reach_breakout_stop_and_negated_buy(self):
        # P0-1: Unreached LIMIT buy (limit $115, spot $125) stays TRIGGER_NOT_REACHED (never POTENTIALLY_STALE)
        lim = _call_row({"limit": "115", "stop": "105"}, op=None, spot="125", condition="LIMIT", text="BUY ACME limit $115, stop $105")
        c_lim = _run(lim, bars_map={"ACME": _bars([(125, 126, 124, 125)], 5), "SPY": _bars([(500,) * 4], 5)},
                     live_state=_live_state([_live_row(price=125.0, atr=5.0)]))["candidates"][0]
        self.assertEqual(c_lim["planner_state"], "TRIGGER_NOT_REACHED")

        # P0-2: Unreached breakout with live spot <= stop stays TRIGGER_NOT_REACHED with advisory warning
        brk = _call_row({"trigger": "130", "stop": "118", "target": "154"}, text="BUY ACME above $130, stop $118, target $154")
        c_brk = _run(brk, bars_map={"ACME": _bars([FLAT, FLAT], 5), "SPY": _bars([(500,) * 4], 5)},
                     live_state=_live_state([_live_row(price=116.0, atr=10.0)]))["candidates"][0]
        self.assertEqual(c_brk["planner_state"], "TRIGGER_NOT_REACHED")
        self.assertIn("STOP_LEVEL_CROSSED_BEFORE_REACH", c_brk["advisory_warnings"])

        # P1-1: Later NEGATED_BUY row invalidates open waiting buy
        neg = {
            "id": 99, "session_id": "s-neg", "ticker": "ACME", "action_proposed": "AVOID",
            "decision_outcome": "RECOMMENDED", "timestamp": "2026-06-03T15:00:00Z",
            "votes": {"source": "chat_recommendation", "record_class": "NEGATED_BUY"},
            "transcript_text": "DO NOT BUY ACME",
        }
        res_neg = _run([brk, neg])
        self.assertEqual(res_neg["candidates"][0]["planner_state"], "INVALIDATED")
        self.assertIn("SUPERSEDED_BY_DEFENSIVE_CALL", res_neg["candidates"][0]["reason_codes"])

    def test_untracked_held_add_cached_sec_and_journal_buy_join(self):
        # Untracked ticker degrades cleanly to DATA_INSUFFICIENT_OR_STALE
        untracked = _call_row({"trigger": "50"}, ticker="GONE")
        res_u = _run(untracked, bars_map={"GONE": _bars([(45, 46, 44, 45)], 5), "SPY": _bars([(500,) * 4], 5)}, live_state=_live_state([]))
        self.assertEqual(res_u["candidates"][0]["planner_state"], "DATA_INSUFFICIENT_OR_STALE")
        self.assertIn("UNTRACKED_IN_LIVE_FEED", res_u["candidates"][0]["reason_codes"])

        # Cached SEC dilution flags ENH_117 BLOCK using real sec_edgar_cache.json schema without live fetch
        row = _call_row({"trigger": "130", "stop": "118"}, action="ADD")
        sec_cache = {"tickers": {"ACME": {"cached_at": NOW_DT.timestamp(), "result": {"dilution_warning_72h": True, "filings": []}}}}
        trades = [
            {"ticker": "ACME", "side": "BUY", "executed_at_utc": "2026-05-01T15:00:00Z"},  # pre-call: ignore
            {"ticker": "ACME", "side": "BUY", "executed_at_utc": "2026-06-03T15:00:00Z"},  # post-call: match
        ]
        with patch.object(sec_edgar, "fetch_recent_sec_filings", side_effect=AssertionError("must not fetch live SEC")):
            res = _run(row, sec_cache=sec_cache, trades=trades, analytics=_analytics())
        c = res["candidates"][0]
        self.assertEqual(c["gate_overlay"]["sec_dilution_status"], "DILUTION_VETO")
        self.assertEqual(c["gate_overlay"]["status"], "BLOCKED_BY_GATE")
        self.assertTrue(c["portfolio_context"]["already_entered_in_journal"])
        self.assertEqual(c["portfolio_context"]["entered_at_utc"], "2026-06-03T15:00:00Z")

        # Stale SEC cache entry reports UNCHECKED_CACHE_STALE
        stale_cache = {"tickers": {"ACME": {"cached_at": NOW_DT.timestamp() - 999999, "result": {"dilution_warning_72h": True}}}}
        res_stale = _run(row, sec_cache=stale_cache, analytics=_analytics())
        self.assertEqual(res_stale["candidates"][0]["gate_overlay"]["sec_dilution_status"], "UNCHECKED_CACHE_STALE")

    def test_input_log_unmutated_and_endpoint_contract(self):
        from fastapi.testclient import TestClient

        raw_log = [_call_row({"trigger": "130", "stop": "118", "target": "154"})]
        before = copy.deepcopy(raw_log)
        _run(raw_log)
        self.assertEqual(raw_log, before)

        class _Store:
            def get_decision_log(self):
                return raw_log

            def list_trades(self, limit=500):
                return []

        client = TestClient(web_server.app)
        with patch.object(web_server, "get_persistence_service", return_value=_Store()), \
                patch.object(web_server, "_load_live_analytics_context", return_value=(_live_state([_live_row()]), {"unallocated_cash_eur": 1000}, {"rate": 1.1}, NOW_DT)), \
                patch.object(web_server.ANALYTICS_ENGINE, "evaluate", return_value=_analytics()), \
                patch.object(web_server, "_with_portfolio_risk", side_effect=lambda b: b), \
                patch.object(web_server.sector_rotation, "get_status", return_value={"ticker_sectors": {}}), \
                patch.dict(fetch_stocks.cache.history, {"ACME": _bars([FLAT, (128, 133, 127, 132)], 10), "SPY": _bars([(500,) * 4], 10)}, clear=True):
            ok = client.get("/api/analytics/entry_planner?limit=10")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["basis"], "advisory_live_opportunity_review_not_execution_or_hit_rate")

        bad = client.get("/api/analytics/entry_planner?limit=abc")
        self.assertEqual(bad.status_code, 422)

        with patch.object(web_server, "get_persistence_service", side_effect=RuntimeError("secret db detail")):
            err = client.get("/api/analytics/entry_planner")
        self.assertEqual(err.status_code, 503)
        self.assertNotIn("secret db detail", err.text)


class TestRecordedCall(unittest.TestCase):
    """Read-only provenance the Owner needs to judge a call; it never changes the planner's own answer."""

    LEVELS = {"trigger": "130", "stop": "118", "target": "154"}

    def _later(self, action, row_id=11):
        return _call_row({}, op=None, condition=None, state=None, action=action, row_id=row_id,
                         ts="2026-06-02T21:00:00Z", text=f"{action} ACME", session_id=f"later-{row_id}")

    def test_superseded_by_is_reported_in_every_state(self):
        call = _call_row(self.LEVELS)
        unusable = _live_state([_live_row(validity="INVALID", freshness="UNAVAILABLE")])
        for later, live, expected, state in (
            ([], None, None, "TRIGGER_CONFIRMED"),
            ([self._later("TRIM")], None, "DEFENSIVE_CALL", "INVALIDATED"),
            ([self._later("TRIM")], unusable, "DEFENSIVE_CALL", "DATA_INSUFFICIENT_OR_STALE"),
            ([self._later("BUY")], unusable, "NEWER_BUY", "DATA_INSUFFICIENT_OR_STALE"),
            ([self._later("BUY"), self._later("AVOID", 12)], None, "DEFENSIVE_CALL", "INVALIDATED"),
            ([self._later("HOLD")], None, None, "TRIGGER_CONFIRMED"),
        ):
            with self.subTest(expected=expected, state=state):
                cand = next(c for c in _run([call, *later], live_state=live)["candidates"] if c["plan_key"] == "id:10")
                self.assertEqual(cand["superseded_by"], expected)
                self.assertEqual(cand["planner_state"], state)

    def test_text_is_shown_with_secrets_and_balances_removed(self):
        cand = _run(_call_row(self.LEVELS, text="BUY ACME above $130, stop $118. Unallocated cash is $4,321.55; about €3,900 free."))["candidates"][0]
        self.assertTrue(cand["recorded_call"]["from_council_reply"])
        self.assertIn("BUY ACME above $130, stop $118", cand["recorded_call"]["text"])
        self.assertNotRegex(cand["recorded_call"]["text"], r"4,321|3,900")
        self.assertFalse(cand["recorded_call"]["text_truncated"])
        long = _run(_call_row(self.LEVELS, text="BUY ACME above $130. " + "x" * 900))["candidates"][0]["recorded_call"]
        self.assertEqual((len(long["text"]), long["text_truncated"]), (500, True))

    def test_very_long_stored_text_is_bounded_before_redaction(self):
        with patch.object(ep, "redact_balances", wraps=ep.redact_balances) as red:
            out = ep._recorded_call({"id": 10, "transcript_text": "1," * 30000}, {"id": 10}, {})
        self.assertLessEqual(len(red.call_args.args[0]), 2000)
        self.assertTrue(out["text_truncated"])

    def test_summary_gives_no_live_figures_without_a_usable_quote(self):
        unusable = _live_state([_live_row(validity="INVALID", freshness="UNAVAILABLE")])
        text = _run(_call_row(self.LEVELS), live_state=unusable)["candidates"][0]["plain_summary"]
        self.assertIn("Stop $118.00.", text)
        self.assertNotRegex(text, r"%|R:R")

    def test_backfilled_rows_are_not_presented_as_council_replies(self):
        row = _call_row(self.LEVELS)
        row["votes"]["source"] = "text_backfill"
        self.assertFalse(_run(row)["candidates"][0]["recorded_call"]["from_council_reply"])

    def test_text_needs_an_exact_decision_id(self):
        row = _call_row(self.LEVELS)
        votes = row["votes"]
        self.assertIsNotNone(ep._recorded_call(row, {"id": 10}, votes)["text"])
        for wb_row in ({"id": 9}, {"id": None}, {}):
            self.assertIsNone(ep._recorded_call(row, wb_row, votes)["text"])
        self.assertIsNone(ep._recorded_call(None, {"id": 10}, votes)["text"])

    def test_halted_call_is_reported_in_every_state(self):
        unusable = _live_state([_live_row(validity="INVALID", freshness="UNAVAILABLE")])
        cand = _run(_call_row(self.LEVELS, council_halted=True), live_state=unusable)["candidates"][0]
        self.assertEqual((cand["planner_state"], cand["council_halted_at_call"]), ("DATA_INSUFFICIENT_OR_STALE", True))


class TestUncheckedGates(unittest.TestCase):
    """A buy rule that could not be evaluated must be reported, never read as clear."""

    ROW = {"trigger": "130", "stop": "118", "target": "154"}
    SENTENCE = "Not checked (data unavailable)"
    NO_SPY = {"spy_posture": "NEUTRAL", "spy_gex": 0.0}
    NO_RATES = {"unknown_inputs": ["rates_credit_stress"]}

    def _one(self, **kw):
        out = _run(_call_row(self.ROW), analytics=_analytics(**kw))
        return {g["rule_id"]: g["missing_inputs"] for g in out["context"]["unchecked_gates"]}, out["candidates"][0]

    def test_complete_readings_are_checked(self):
        for kw in ({}, {"spy_posture": "NEUTRAL", "spy_gex": 0.2}, {"spy_gex": None}):
            with self.subTest(kw=kw):
                unchecked, cand = self._one(**kw)
                self.assertEqual(unchecked, {})
                self.assertEqual(cand["gate_overlay"]["unchecked_gates"], [])
                self.assertNotIn(self.SENTENCE, cand["plain_summary"])

    def test_missing_readings_are_reported_without_changing_gate_or_state(self):
        _, base = self._one()
        spy, rates = ["SPY options data"], ["rates and credit data"]
        for kw, expected, name in (
            ({"vix": None}, {"ENH_72": ["VIX"]}, "volatility veto"),
            ({"vvix": None}, {"ENH_72": ["VVIX"]}, "volatility veto"),
            (self.NO_SPY, {"MANDATE_48": spy}, "SPY gamma veto"),
            ({"spy_posture": "NEUTRAL", "spy_gex": None}, {"MANDATE_48": spy}, "SPY gamma veto"),
            (self.NO_RATES, {"A-3": rates}, "rates and credit cap"),
            ({"vix": None, "vvix": None, **self.NO_SPY, **self.NO_RATES},
             {"ENH_72": ["VIX", "VVIX"], "MANDATE_48": spy, "A-3": rates},
             "volatility veto, SPY gamma veto, rates and credit cap"),
        ):
            with self.subTest(kw=kw):
                unchecked, cand = self._one(**kw)
                self.assertEqual(unchecked, expected)
                self.assertEqual(cand["gate_overlay"]["unchecked_gates"], list(expected))
                self.assertIn(f"{self.SENTENCE}: {name}.", cand["plain_summary"])
                self.assertEqual(cand["planner_state"], base["planner_state"])
                self.assertEqual({k: v for k, v in cand["gate_overlay"].items() if k != "unchecked_gates"},
                                 {k: v for k, v in base["gate_overlay"].items() if k != "unchecked_gates"})

    def test_fired_veto_is_a_complete_answer_but_another_veto_is_not(self):
        vol = {"rule_id": "ENH_72", "action": "VETO_NEW_RISK", "reason": "VVIX high"}
        spy = {"rule_id": "MANDATE_48", "action": "FREEZE_NEW_CAPITAL", "reason": "short gamma"}
        self.assertEqual(self._one(vix=None, global_vetoes=[vol])[0], {})
        self.assertEqual(self._one(spy_posture="SHORT_GAMMA", spy_gex=-0.5, global_vetoes=[spy])[0], {})
        unchecked, cand = self._one(vix=None, global_vetoes=[spy])
        self.assertEqual(list(unchecked), ["ENH_72"])
        self.assertEqual(cand["gate_overlay"]["status"], "BLOCKED_BY_GATE")
        self.assertIn(self.SENTENCE, cand["plain_summary"])

    def test_missing_analytics_leaves_every_rule_unchecked(self):
        out = _run([], analytics={})
        self.assertEqual([g["rule_id"] for g in out["context"]["unchecked_gates"]], ["ENH_72", "MANDATE_48", "A-3", "ENH_47"])

    def test_calendar_without_an_event_ahead_is_not_read_as_quiet(self):
        for calendar in ({"shield_active": False, "next_event": None, "calendar_coverage_exhausted": True}, {}, None):
            with self.subTest(calendar=calendar):
                out = _run(_call_row(self.ROW), analytics={**_analytics(), "macro_calendar": calendar})
                self.assertEqual(out["context"]["unchecked_gates"], [{"rule_id": "ENH_47", "missing_inputs": ["upcoming economic events"]}])
                self.assertEqual(out["candidates"][0]["gate_overlay"]["status"], "CLEAR")
                self.assertIn(f"{self.SENTENCE}: macro event cap.", out["candidates"][0]["plain_summary"])

    def test_filings_that_were_not_checked_are_reported_for_that_stock_only(self):
        old = {"cached_at": NOW_DT.timestamp() - 30 * 86400, "result": {"filings": []}}
        for cache in ({}, {"tickers": {"OTHR": old}}, {"tickers": {"ACME": old}}):
            with self.subTest(cache=cache):
                out = _run(_call_row(self.ROW), sec_cache=cache)
                self.assertEqual(out["context"]["unchecked_gates"], [])
                self.assertEqual(out["candidates"][0]["gate_overlay"]["unchecked_gates"], ["ENH_117"])
                self.assertEqual(out["candidates"][0]["gate_overlay"]["status"], "CLEAR")
                self.assertIn(f"{self.SENTENCE}: SEC dilution check.", out["candidates"][0]["plain_summary"])

    def test_real_engine_output_for_a_feed_without_options_or_rates(self):
        import analytics_engine as ae
        from macro_calendar import get_macro_calendar_status

        def row(sym, **kw):
            return {"ticker": sym, "price": 20.0, "price_validity": "VALID", "freshness": "CURRENT", **kw}

        def unchecked(posture, gex, rates):
            regime = ae.classify_regime([row("^VIX"), row("^VVIX"), row("SPY", dealer_posture=posture, net_gex_total=gex)], "OPEN")
            vetoes = {v["rule_id"] for v in ae.AnalyticsEngine._evaluate_global_vetoes(regime)}
            reading = ep.spy_gamma_reading(regime, 1000, 1800, 1060)
            return [g["rule_id"] for g in ep._unchecked_gates(regime, ae.compute_new_buy_limits(rates, None), vetoes, reading["status"], get_macro_calendar_status(NOW_DT))]

        self.assertEqual(unchecked("NEUTRAL", 0.0, None), ["MANDATE_48", "A-3"])
        self.assertEqual(unchecked("LONG_GAMMA", 1.2, {"state": "CALM"}), [])
        self.assertEqual(unchecked("SHORT_GAMMA", -1.2, {"state": "WARNING"}), [])


class TestSpyGammaAge(unittest.TestCase):
    """An old SPY gamma reading never counts as an all-clear, and never lifts an active buy freeze."""

    ROW = {"trigger": "130", "stop": "118", "target": "154"}
    FREEZE = {"rule_id": "MANDATE_48", "action": "FREEZE_NEW_CAPITAL", "reason": "short gamma"}

    def _ctx(self, age, analytics=None, **kw):
        fetched = None if age is None else NOW_DT.timestamp() - age
        out = _run(_call_row(self.ROW), analytics=analytics, spy_gamma_fetched_at=fetched, **kw)
        return out["context"], out["candidates"][0]

    def test_age_boundary_uses_the_feed_limit(self):
        limit = fetch_stocks.GEX_REFRESH_TTL_SECONDS
        for age, status in ((0, "CURRENT"), (limit - 1, "CURRENT"), (limit, "OLD"), (3 * 86400, "OLD")):
            with self.subTest(age=age):
                ctx, cand = self._ctx(age)
                self.assertEqual(ctx["spy_gamma_reading"]["status"], status)
                self.assertRegex(ctx["spy_gamma_reading"]["as_of_utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                want = [] if status == "CURRENT" else [{"rule_id": "MANDATE_48", "missing_inputs": ["recent SPY options data"]}]
                self.assertEqual(ctx["unchecked_gates"], want)
                self.assertEqual((cand["planner_state"], cand["gate_overlay"]["status"]), ("TRIGGER_CONFIRMED", "CLEAR"))

    def test_unprovable_age_is_not_current(self):
        now = NOW_DT.timestamp()
        for fetched, limit in ((None, 1800), (0, 1800), (float("nan"), 1800), (True, 1800), ("x", 1800), (now + 3600, 1800), (now, None), (now, 0)):
            with self.subTest(fetched=fetched, limit=limit):
                out = _run(_call_row(self.ROW), spy_gamma_fetched_at=fetched, spy_gamma_max_age_sec=limit)
                self.assertEqual(out["context"]["spy_gamma_reading"], {"status": "UNKNOWN_AGE", "as_of_utc": None})
                self.assertEqual([g["rule_id"] for g in out["context"]["unchecked_gates"]], ["MANDATE_48"])

    def test_old_reading_keeps_an_active_freeze(self):
        short = _analytics(spy_posture="SHORT_GAMMA", spy_gex=-0.5, global_vetoes=[self.FREEZE])
        for age in (60, 86400, None):
            with self.subTest(age=age):
                ctx, cand = self._ctx(age, short)
                self.assertEqual((cand["gate_overlay"]["status"], ctx["blocking_veto_count"]), ("BLOCKED_BY_GATE", 1))
                self.assertEqual(ctx["unchecked_gates"], [])

    def test_missing_reading_stays_missing_whatever_the_fetch_time(self):
        ctx, _ = self._ctx(60, _analytics(spy_posture="NEUTRAL", spy_gex=0.0))
        self.assertEqual(ctx["spy_gamma_reading"], {"status": "MISSING", "as_of_utc": None})
        self.assertEqual(ctx["unchecked_gates"][0]["missing_inputs"], ["SPY options data"])


class TestCapApplies(unittest.TestCase):
    """`drift.cap_applies` is the single decision behind the summary, the chip and PRICE_CAP_EXCEEDED."""

    LIMIT_ROW = dict(op=None, spot="125", condition="LIMIT", text="BUY ACME limit $115, stop $105")

    def _limit(self, bars, price):
        row = _call_row({"limit": "115", "stop": "105"}, **self.LIMIT_ROW)
        return _run(row, bars_map={"ACME": bars, "SPY": _bars([(500,) * 4], 40)},
                    live_state=_live_state([_live_row(price=price)]))["candidates"][0]

    def test_unreached_limit_above_its_limit_is_not_a_cap_breach(self):
        c = self._limit(_bars([(125, 126, 124, 125)], 5), 125.0)
        self.assertEqual(c["planner_state"], "TRIGGER_NOT_REACHED")
        self.assertIs(c["drift"]["cap_applies"], False)
        self.assertIs(c["drift"]["cap_breached"], True)
        self.assertNotIn("Above stated max", c["plain_summary"])
        self.assertIn("vs $115.00 limit", c["plain_summary"])

    def test_unreached_pullback_trigger_stays_not_reached(self):
        row = _call_row({"trigger": "115", "max_price": "116", "stop": "105"}, op="<=", spot="125",
                        text="BUY ACME if it falls to $115, max $116, stop $105")
        c = _run(row, bars_map={"ACME": _bars([(125, 126, 124, 125)], 5), "SPY": _bars([(500,) * 4], 5)},
                 live_state=_live_state([_live_row(price=125.0)]))["candidates"][0]
        self.assertEqual(c["planner_state"], "TRIGGER_NOT_REACHED")
        self.assertIs(c["drift"]["cap_applies"], False)
        self.assertNotIn("Above stated max", c["plain_summary"])

    def test_expired_unreached_limit_is_stale_by_age_only(self):
        c = self._limit(_bars([(125, 126, 124, 125)], 40), 125.0)
        self.assertEqual(c["waiting_buy_outcome"], "NOT_REACHED")
        self.assertEqual(c["planner_state"], "POTENTIALLY_STALE")
        self.assertEqual(c["reason_codes"], ["BEYOND_WATCH_WINDOW"])
        self.assertNotIn("Above stated max", c["plain_summary"])

    def test_applicable_breaches_keep_their_warning(self):
        capped = _call_row({"trigger": "130", "max_price": "134", "stop": "118", "target": "160"})
        breakout = _run(capped, live_state=_live_state([_live_row(price=136.0)]))["candidates"][0]
        reached_limit = self._limit(_bars([(125, 126, 124, 125), (118, 119, 114, 116)], 5), 120.0)
        for c, cap in ((breakout, "134.00"), (reached_limit, "115.00")):
            with self.subTest(cap):
                self.assertIs(c["drift"]["cap_applies"], True)
                self.assertEqual(c["planner_state"], "POTENTIALLY_STALE")
                self.assertIn("PRICE_CAP_EXCEEDED", c["reason_codes"])
                self.assertIn(f"Above stated max ${cap}.", c["plain_summary"])

    def test_missing_cap_or_quote_is_unknown_not_false(self):
        no_cap = _run(_call_row({"trigger": "130", "stop": "118"}))["candidates"][0]["drift"]
        self.assertEqual((no_cap["cap_price"], no_cap["cap_applies"], no_cap["cap_breached"]), (None, None, None))
        no_quote = _run(_call_row({"trigger": "130", "max_price": "134"}), live_state=_live_state([]))["candidates"][0]
        self.assertEqual((no_quote["drift"]["cap_applies"], no_quote["drift"]["cap_breached"]), (True, None))
        self.assertNotIn("Above stated max", no_quote["plain_summary"])

    def test_limit_without_history_does_not_claim_a_breach(self):
        c = self._limit(None, 125.0)
        self.assertEqual(c["planner_state"], "DATA_INSUFFICIENT_OR_STALE")
        self.assertIsNone(c["drift"]["cap_applies"])
        self.assertNotIn("Above stated max", c["plain_summary"])

    def test_unproven_price_basis_makes_no_level_claims(self):
        live = _live_state([_live_row(price=136.0)])
        breakout = _call_row({"trigger": "130", "max_price": "134", "stop": "140", "target": "160"})
        met = _call_row({"trigger": "120", "limit": "120", "stop": "140"}, op="<=", state="CONDITION_MET", text="BUY ACME below $120")
        late = _bars([FLAT], 10, Stock_Splits={})
        late.index = late.index + pd.Timedelta(days=28)  # history that starts after the call
        for name, row, bars in (("breakout", breakout, None), ("met", met, None), ("met, short history", met, late)):
            with self.subTest(name):
                c = _run(row, bars_map={"ACME": bars}, live_state=live)["candidates"][0]
                self.assertEqual(c["planner_state"], "DATA_INSUFFICIENT_OR_STALE")
                self.assertEqual(c["reason_codes"].count("NO_PRICE_HISTORY"), 1)
                self.assertEqual((c["split_factor"], c["drift"]["cap_applies"], c["risk_reward"]["rr_status"]), (None, None, "UNAVAILABLE"))
                self.assertIn("Stated prices not compared", c["plain_summary"])
                for claim in ("Above stated max", "below stop", "No stop stated", "No target stated"):
                    self.assertNotIn(claim, c["plain_summary"])

    def test_limit_below_a_breakout_is_not_a_maximum(self):
        row = _call_row({"trigger": "130", "limit": "125", "stop": "118"}, text="BUY ACME above $130, then limit $125")
        c = _run(row, live_state=_live_state([_live_row(price=127.0)]))["candidates"][0]
        self.assertEqual(c["planner_state"], "DATA_INSUFFICIENT_OR_STALE")
        self.assertIsNone(c["drift"]["cap_applies"])
        self.assertNotIn("Above stated max", c["plain_summary"])

    def test_unusable_quote_proves_no_breach(self):
        row = _call_row({"trigger": "130", "max_price": "134"})
        c = _run(row, live_state=_live_state([_live_row(price=136.0, validity="INVALID")]))["candidates"][0]
        self.assertEqual(c["quote_mode"], "UNAVAILABLE")
        self.assertIsNone(c["drift"]["cap_breached"])


class TestCacheOnlyHistory(unittest.TestCase):
    # The display limit needs 120 shared sessions of returns.
    ACME = _bars([FLAT, (128, 133, 127, 132)] + [(132 + i % 3,) * 4 for i in range(128)])
    SPY = _bars([(500 + i % 7,) * 4 for i in range(130)])

    def _guarded(self, stack, cached):
        """Arms every way out to a provider, the network, the disk or the database; returns what was attempted."""
        attempts = []

        def trap(name):
            def _blocked(*args, **kwargs):
                attempts.append(name)
                raise AssertionError(f"forbidden call: {name}")
            return _blocked

        import requests
        import yfinance
        real_connect, real_open = socket.socket.connect, builtins.open

        def connect(sock, address):
            if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
                return real_connect(sock, address)  # the event loop's own socket pair
            attempts.append("socket")
            raise AssertionError("forbidden network connection")

        def guarded_open(file, mode="r", *args, **kwargs):
            if set(str(mode)) & set("wax+"):
                attempts.append(f"write {file}")
                raise AssertionError("forbidden write")
            return real_open(file, mode, *args, **kwargs)

        for target, name in (
            (yfinance, "Ticker"), (yfinance, "download"), (requests.Session, "request"),
            (dbt, "_default_history_provider"), (fetch_stocks, "safe_yf_get"), (web_server, "fetch_recent_sec_filings"),
            (sec_edgar, "fetch_recent_sec_filings"), (sec_edgar, "_write_cache"),
            (web_server.sector_rotation, "refresh"), (web_server.fx_rates, "refresh_eurusd"),
            (web_server.ALERT_MONITOR, "upsert_rules"), (type(fetch_stocks.cache), "save_to_disk"),
            (type(fetch_stocks.cache), "load_from_disk"), (os, "replace"),
        ):
            stack.enter_context(patch.object(target, name, side_effect=trap(name)))
        stack.enter_context(patch.object(socket.socket, "connect", connect))
        stack.enter_context(patch.object(builtins, "open", guarded_open))
        stack.enter_context(patch.dict(fetch_stocks.cache.history, cached, clear=True))
        # A remembered miss or a Yahoo cooldown would hide a fetching provider.
        stack.enter_context(patch.dict(dbt._BACKTEST_HIST_CACHE, {}, clear=True))
        if dbt.YAHOO_THROTTLE is not None:
            stack.enter_context(patch.object(dbt.YAHOO_THROTTLE, "cooling_down", return_value=False))
        return attempts

    def _get(self, log, cached, query=""):
        from fastapi.testclient import TestClient

        class _Store:
            """Has the two reads only, so any write attempt fails."""

            def get_decision_log(self):
                return log

            def list_trades(self, limit=500):
                return []

        looked_up = []
        real_lookup = ep.cached_history_provider

        def lookup(symbol):
            looked_up.append(symbol)
            return real_lookup(symbol)

        context = (_live_state([_live_row()]), {"unallocated_cash_eur": 1000}, {"rate": 1.1}, NOW_DT)
        with ExitStack() as stack:
            client = TestClient(web_server.app)
            attempts = self._guarded(stack, cached)
            stack.enter_context(patch.object(web_server, "get_persistence_service", return_value=_Store()))
            stack.enter_context(patch.object(web_server, "_load_live_analytics_context", return_value=context))
            stack.enter_context(patch.object(web_server.ANALYTICS_ENGINE, "evaluate", return_value=_analytics()))
            stack.enter_context(patch.object(ep, "cached_history_provider", lookup))
            response = client.get(f"/api/analytics/entry_planner{query}")
            self.assertEqual(set(fetch_stocks.cache.history), set(cached))
            self.assertEqual(dbt._BACKTEST_HIST_CACHE, {})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(attempts, [])
        return response.json(), looked_up

    def test_endpoint_takes_the_gamma_age_from_the_feed_cache(self):
        now = datetime.now(timezone.utc).timestamp()
        for fetched, status in (({"SPY": now - 60}, "CURRENT"), ({"SPY": now - 7200}, "OLD"), ({"QQQ": now}, "UNKNOWN_AGE")):
            with self.subTest(status=status), patch.dict(fetch_stocks.cache.last_gex_fetch, fetched, clear=True):
                body, _ = self._get([], {})
                self.assertEqual(body["context"]["spy_gamma_reading"]["status"], status)

    def test_no_waiting_buys_means_no_history_lookup(self):
        for log in ([], [_call_row({}, op=None, condition="UNCONDITIONAL", state="NO_CONDITION", action="SELL")]):
            body, looked_up = self._get(log, {})
            self.assertEqual((body["candidates"], looked_up), ([], []))
            self.assertEqual(body["context"]["benchmark_history_status"], "NOT_REQUIRED")

    def test_cached_history_is_used_and_matches_an_injected_provider(self):
        row = _call_row({"trigger": "130", "stop": "118", "target": "154"})
        frames = {"ACME": self.ACME, "SPY": self.SPY}
        body, looked_up = self._get([row], frames)
        self.assertEqual(sorted(looked_up), ["ACME", "SPY"])
        self.assertEqual(body["context"]["benchmark_history_status"], "AVAILABLE")
        got = body["candidates"][0]
        want = _run(row, bars_map=frames)["candidates"][0]
        self.assertEqual((got["planner_state"], got["reached_price_adj"]), ("TRIGGER_CONFIRMED", 130.0))
        self.assertIsNotNone(got["portfolio_context"]["merton_display_limit_pct"])
        self.assertEqual(got["portfolio_context"]["merton_display_limit_pct"], want["portfolio_context"]["merton_display_limit_pct"])

    def test_missing_spy_history_is_reported_and_leaves_the_setup_alone(self):
        body, _ = self._get([_call_row({"trigger": "130", "stop": "118", "target": "154"})], {"ACME": self.ACME})
        c = body["candidates"][0]
        self.assertEqual(body["context"]["benchmark_history_status"], "UNAVAILABLE")
        self.assertIsNone(c["portfolio_context"]["merton_display_limit_pct"])
        self.assertEqual(c["planner_state"], "TRIGGER_CONFIRMED")

    def test_cache_miss_is_insufficient_data_and_never_fetched(self):
        met = _call_row({"trigger": "120", "stop": "105"}, op="<=", state="CONDITION_MET", row_id=11, session_id="s-2",
                        ticker="MISS", text="BUY MISS below $120")
        body, looked_up = self._get([_call_row({"trigger": "130", "stop": "118"}), met], {})
        self.assertEqual(set(looked_up), {"ACME", "MISS", "SPY"})
        self.assertEqual(len(body["candidates"]), 2)
        for c in body["candidates"]:
            self.assertEqual(c["planner_state"], "DATA_INSUFFICIENT_OR_STALE")
            self.assertIn("NO_PRICE_HISTORY", c["reason_codes"])
        # With a valid quote, an already-met call still needs history to rule out a later split.
        alone = _run({**met, "ticker": "ACME"}, bars_map={"SPY": self.SPY}, live_state=_live_state([_live_row(price=119.0)]))
        self.assertEqual(alone["candidates"][0]["planner_state"], "DATA_INSUFFICIENT_OR_STALE")
        self.assertEqual(alone["candidates"][0]["reason_codes"], ["NO_PRICE_HISTORY"])

    def test_evaluator_default_is_cache_only_too(self):
        with ExitStack() as stack:
            attempts = self._guarded(stack, {})
            result = ep.evaluate_entry_opportunities([_call_row({"trigger": "130"})], live_state=_live_state([_live_row()]),
                                                     analytics_bundle=_analytics(), now_utc=NOW_DT)
        self.assertEqual(attempts, [])
        self.assertEqual(result["candidates"][0]["planner_state"], "DATA_INSUFFICIENT_OR_STALE")

    def test_the_traps_do_catch_the_old_provider(self):
        """Proves the instrumentation: the fetching provider would be seen on a cache miss."""
        fetching = dbt._default_history_provider
        with ExitStack() as stack:
            attempts = self._guarded(stack, {})
            fetching("ACME")
        self.assertEqual(attempts, ["Ticker"])


if __name__ == "__main__":
    unittest.main()
