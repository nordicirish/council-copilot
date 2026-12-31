"""Deterministic tests for Phase 4.1 read-only Entry Opportunity Planner (python/entry_planner.py).

Synthetic fixtures only. Zero network calls, zero disk writes, zero production DB access.
"""

from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import os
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
import entry_planner as ep  # noqa: E402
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


def _analytics(regime="BULL_QUIET", vix=15.0, global_vetoes=None, size_cap=1.0, blocked_setups=None, hours_away=72.0):
    return {
        "regime": {
            "volatility_state": regime,
            "vix": vix,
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
                patch.object(ep, "_default_history_provider", return_value=_bars([FLAT, (128, 133, 127, 132)], 10)):
            ok = client.get("/api/analytics/entry_planner?limit=10")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["basis"], "advisory_live_opportunity_review_not_execution_or_hit_rate")

        bad = client.get("/api/analytics/entry_planner?limit=abc")
        self.assertEqual(bad.status_code, 422)

        with patch.object(web_server, "get_persistence_service", side_effect=RuntimeError("secret db detail")):
            err = client.get("/api/analytics/entry_planner")
        self.assertEqual(err.status_code, 503)
        self.assertNotIn("secret db detail", err.text)


if __name__ == "__main__":
    unittest.main()
