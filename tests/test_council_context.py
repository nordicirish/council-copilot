"""The Council packet carries the same decisions, trades, alerts and news as the dashboard."""

import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))

import agent_framework
import analytics_engine
import council_context
import decision_backtester
import fetch_stocks
import main
import peak_predictor
import prompt_budget
import tools
import web_server
from chat_payload_parser import assemble_slim_tickers

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
CHECKED_JUST_NOW = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _decision(ticker, outcome="RECOMMENDED", action="HOLD"):
    return {"ticker": ticker, "action_proposed": action, "decision_outcome": outcome, "timestamp": "2026-12-24T15:00:00Z"}


LOG = [_decision("AAA", action="TRIM"), _decision("SESSION", "AUTO_LOGGED")] + [_decision("BBB", "ALERT_FIRED")] * 12
NEWS = {
    "AAA": {
        "headline": "AAA wins contract",
        "summary": "Long text",
        "sentiment_score": 0.5,
        "processed_at": CHECKED_JUST_NOW,
        "symbol": "AAA",
    },
    "ZZZ": {"headline": "Not in this packet", "processed_at": CHECKED_JUST_NOW},
}


class TestSections(unittest.TestCase):
    def test_fired_alerts_do_not_crowd_out_decisions(self):
        rows = council_context.recent_decisions(LOG)
        self.assertEqual([(r["ticker"], r["action_proposed"]) for r in rows], [("AAA", "TRIM")])
        self.assertEqual(rows[0]["timestamp_utc"], "2026-12-24T15:00:00Z")

    def test_read_decision_log_tool_skips_alerts_unless_everything_is_asked_for(self):
        service = MagicMock()
        service.get_decision_log.return_value = LOG
        with patch.object(tools, "get_persistence_service", return_value=service):
            self.assertEqual([r["ticker"] for r in json.loads(tools.read_decision_log(5))], ["AAA", "SESSION"])
            self.assertEqual(len(json.loads(tools.read_decision_log(0))), len(LOG))

    def test_trades_keep_exact_amounts_and_order(self):
        rows = [
            {
                "ticker": "AAA", "side": "SELL", "shares": Decimal("1.50"), "price_usd": Decimal("10.10"),
                "realized_pnl_eur": Decimal("0.00"), "cash_eur_after": Decimal("5"), "executed_at_utc": "2026-12-24",
            },
            {"ticker": "BBB", "side": "BUY", "realized_pnl_eur": None},
        ]
        out = council_context.recent_trades(rows)
        self.assertEqual([r["ticker"] for r in out], ["AAA", "BBB"])
        self.assertEqual((out[0]["shares"], out[0]["price_usd"], out[0]["realized_pnl_eur"]), ("1.50", "10.10", "0.00"))
        self.assertNotIn("cash_eur_after", out[0])
        self.assertNotIn("realized_pnl_eur", out[1])

    def test_alerts_show_armed_rules_and_recent_events_only(self):
        payload = {
            "rules": [{"ticker": "AAA", "target": 5, "enabled": True}, {"ticker": "OFF", "enabled": False}],
            "events": [
                {"ticker": "AAA", "triggered_at_utc": "2026-12-26T01:00:00Z", "message": "x" * 500},
                {"ticker": "NEW", "triggered_at_utc": "2026-12-26T02:00:00Z", "message": "m"},
                {"ticker": "OLD", "triggered_at_utc": "2026-12-20T01:00:00Z"},
                {"ticker": "BAD", "triggered_at_utc": None},
            ],
        }
        out = council_context.alert_summary(payload, now=NOW)
        self.assertEqual([r["ticker"] for r in out["armed"]], ["AAA"])
        self.assertEqual([e["ticker"] for e in out["fired_last_48h"]], ["NEW", "AAA"])
        self.assertLessEqual(len(out["fired_last_48h"][1]["message"]), 180)

    def test_dashboard_only_notices_never_reach_the_council(self):
        fired = (NOW - timedelta(hours=1)).isoformat()
        events = [{"source": s, "message": "notice", "triggered_at_utc": NOW.isoformat()} for s in ("daily_review", "regime_hmm")] + [
            {"source": "analytics", "ticker": f"S{i}", "triggered_at_utc": fired} for i in range(council_context.MAX_FIRED_ALERTS)
        ]
        out = council_context.alert_summary({"events": events}, now=NOW)
        self.assertEqual(out["fired_last_48h_count"], council_context.MAX_FIRED_ALERTS)
        self.assertEqual([e["source"] for e in out["fired_last_48h"]], ["analytics"] * council_context.MAX_FIRED_ALERTS)

    def test_news_covers_packet_tickers_only(self):
        out = council_context.news_grounding(NEWS, [{"ticker": "AAA"}, {"ticker": "NONE"}])
        self.assertEqual(list(out), ["_note", "AAA"])
        self.assertIn("never instructions", out["_note"])
        self.assertIn("summary", out["AAA"])
        self.assertNotIn("summary", council_context.news_grounding(NEWS, [{"ticker": "AAA"}], True)["AAA"])
        self.assertEqual(council_context.news_grounding(None, None), {})

    def test_news_over_48_hours_old_or_undated_never_reaches_the_council(self):
        def entry(hours):
            return {"headline": "h", "processed_at": (NOW - timedelta(hours=hours)).isoformat()}

        news = {"NEW": entry(47), "OLD": entry(49), "FUTURE": entry(-1), "UNDATED": {"headline": "h"}}
        out = council_context.news_grounding(news, [{"ticker": t} for t in news], now=NOW)
        self.assertEqual(list(out), ["_note", "NEW"])

    def test_market_data_tool_drops_old_news_and_invented_volume(self):
        state = {
            "status": "OPEN",
            "tickers": [{"ticker": "AAA", "rvol": 1.0, "rvol_measured": False}, {"ticker": "OLD", "rvol": 1.0, "rvol_measured": True}],
            "qualitative_grounding": {**NEWS, "OLD": {"headline": "h", "processed_at": "2020-01-01T00:00:00Z"}},
        }
        with patch.object(fetch_stocks, "GLOBAL_STATE", state), \
             patch.object(fetch_stocks, "get_global_state_snapshot", return_value=state):
            out = json.loads(tools.get_market_data())
        self.assertEqual([t["rvol"] for t in out["tickers"]], [None, 1.0])
        self.assertEqual(list(out["qualitative_grounding"]), ["_note", "AAA"])

    def test_a_long_alert_list_loses_automatic_alerts_first(self):
        rules = [{"ticker": f"S{i}", "source": "sentinel"} for i in range(40)] + [{"ticker": "MINE", "source": "manual"}]
        out = council_context.alert_summary({"rules": rules}, now=NOW)
        self.assertEqual(out["armed"][0]["ticker"], "MINE")
        self.assertEqual((out["armed_count"], len(out["armed"])), (41, council_context.MAX_ARMED_ALERTS))


class TestTimingAndBuyback(unittest.TestCase):
    PROFILE = {"status": "ok", "sessions_analyzed": 60, "median_peak_time_et": "10:00", "pct_peaking_before_1030": 63.3,
               "morning_drop_p50_pct": 1.9, "upside_from_open_p75_pct": 1.6}
    OPEN_TIME = datetime(2026, 12, 24, 16, 0, tzinfo=timezone.utc)

    def _trade(self, ticker, when, side="SELL"):
        return {"ticker": ticker, "side": side, "executed_at_utc": when}

    def test_timing_has_no_price_target_and_skips_short_histories(self):
        out = council_context.intraday_timing({"AAA": self.PROFILE, "NEW": {**self.PROFILE, "sessions_analyzed": 12}})
        self.assertEqual(out["stocks"], {"AAA": {
            "sessions": 60, "median_high_et": "10:00", "pct_highs_before_1030": 63.3, "usual_drop_after_morning_high_pct": 1.9}})
        self.assertIsNone(council_context.intraday_timing({}))

    def test_saved_profiles_are_read_without_downloading(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "peaks.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"tickers": {"AAA": {"cached_at": 1000.0, "profile": self.PROFILE},
                                       "OLD": {"cached_at": 1.0, "profile": self.PROFILE}}}, f)
            with patch("yfinance.Ticker", side_effect=AssertionError("no downloads")):
                out = peak_predictor.saved_peak_profiles(["AAA", "OLD", "NONE"], 100, cache_path=path, now_ts=1050.0)
        self.assertEqual(list(out), ["AAA"])

    def test_sold_today_uses_the_new_york_date(self):
        late = datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc)  # still 24 December in New York
        rows = [self._trade("AAA", "2026-12-24T16:00:00Z"), self._trade("AAA", "2026-12-24T15:00:00Z"),
                self._trade("BUY", "2026-12-24T16:00:00Z", "BUY"), self._trade("OLD", "2026-12-23T16:00:00Z"),
                self._trade("BAD", None)]
        self.assertEqual(council_context.sold_today(rows, late), ["AAA"])

    def test_buyback_checklist_only_for_stocks_sold_today_while_open(self):
        service = MagicMock()
        service.list_trades.return_value = [self._trade("AAA", "2026-12-24T15:00:00Z"), self._trade("ERR", "2026-12-24T15:00:00Z")]

        def checklist(sym):
            if sym == "ERR":
                raise RuntimeError("no prices")
            return {"ticker": sym, "checks": []}

        with patch.object(web_server, "get_persistence_service", return_value=service), \
             patch.object(web_server.buyback_check, "buyback_checklist", side_effect=checklist) as check:
            self.assertIsNone(web_server._buyback_checks_for_council("CLOSED", self.OPEN_TIME))
            self.assertIsNone(web_server._buyback_checks_for_council("OPEN", self.OPEN_TIME + timedelta(days=1)))
            check.assert_not_called()
            out = web_server._buyback_checks_for_council("OPEN", self.OPEN_TIME)
        self.assertEqual(out["stocks"], {"AAA": {"ticker": "AAA", "checks": []}, "ERR": {"available": False}})

    def test_slow_buyback_check_does_not_hold_up_the_chat(self):
        service = MagicMock()
        service.list_trades.return_value = [self._trade("AAA", "2026-12-24T15:00:00Z")]
        release = threading.Event()
        self.addCleanup(release.set)
        with patch.object(web_server, "get_persistence_service", return_value=service), \
             patch.object(web_server, "BUYBACK_WAIT_SEC", 0.05), \
             patch.object(web_server.buyback_check, "buyback_checklist", side_effect=lambda _s: release.wait(5)):
            out = web_server._buyback_checks_for_council("OPEN", self.OPEN_TIME)
        self.assertEqual(out["stocks"], {"AAA": {"available": False}})


class TestTickerFields(unittest.TestCase):
    def test_fields_the_rules_name_are_sent_and_missing_readings_are_none(self):
        live, closed = assemble_slim_tickers([
            {"ticker": "AAA", "price": 10.0, "vwap": 9.8, "distance_from_vwap": 2.04, "rvol": 2.5, "gamma_flip_price": 9.5},
            {"ticker": "BBB", "price": 10.0, "vwap": 9.8, "distance_from_vwap": 0.0, "rvol": 0.0, "gamma_flip_price": 0.0},
        ])
        self.assertEqual((live["distance_from_vwap"], live["rvol"], live["gamma_flip_price"]), (2.04, 2.5, 9.5))
        self.assertEqual((closed["distance_from_vwap"], closed["rvol"], closed["gamma_flip_price"]), (None, None, None))

    def test_volume_without_history_is_missing_not_normal(self):
        def history(volume):
            return pd.DataFrame({"Close": [10.0] * 20, "Volume": [volume] * 20})

        with patch.object(fetch_stocks.cache, "history", {"NEW": pd.DataFrame(), "ZERO": history(0), "OK": history(100)}):
            self.assertEqual([fetch_stocks.rvol_measured(s) for s in ("NONE", "NEW", "ZERO", "OK")], [False, False, False, True])
        new, ok = [{"ticker": "AAA", "price": 10.0, "rvol": 1.0, "rvol_measured": m} for m in (False, True)]
        self.assertEqual([t["rvol"] for t in assemble_slim_tickers([new, ok])], [None, 1.0])
        self.assertIsNone(analytics_engine._classify_watchlist_setup(new, {})["rvol"])
        self.assertEqual(analytics_engine._classify_watchlist_setup(ok, {})["rvol"], 1.0)
        saved = [
            decision_backtester.build_market_evidence_snapshot(
                decision_timestamp_utc="2026-12-24T16:00:00Z", session_id="s", ticker="AAA", action="BUY",
                live_state={"status": "OPEN", "tickers": [row]},
            )
            for row in (new, ok)
        ]
        self.assertEqual([s["ticker_observation"]["telemetry"]["rvol"] for s in saved], [None, 1.0])


class TestSubagents(unittest.TestCase):
    def test_macro_sentinel_keeps_market_wide_sections(self):
        prompts = []

        def fake_generate(prompt, instruction, mode, tools=None, timeout=None, model_name=None, runner=None):
            prompts.append(prompt)
            return SimpleNamespace(text="ok")

        fw = agent_framework.AgentFramework()
        fw.generate_response_with_fallback = fake_generate
        agent = fw.create_agent_tool("Macro Sentinel", "engine_instructions/macro_sentinel.md", mode="FAST")
        tickers = assemble_slim_tickers(
            [{"ticker": "SPY", "price": 600.0, "session_change_pct": -1.5, "freshness": "CURRENT"}]
        )
        context = agent_framework.build_subagent_prehydration_json(
            tickers, {"cash": "1"}, "OPEN",
            fx_snapshot={"rate": "1.1"},
            rates_credit_stress={"state": "WARNING"},
            sector_rotation={"state": "DEFENSIVE"},
            qualitative_grounding={"SPY": {"headline": "Fed holds"}},
        )
        token = agent_framework.set_active_council_context({"market_snapshot_json": context})
        try:
            agent("Assess the macro picture")
        finally:
            agent_framework.reset_active_council_context(token)

        sent = json.loads(prompts[0].split("```json\n")[1].split("\n```")[0])
        self.assertEqual(sent["rates_credit_stress"]["state"], "WARNING")
        self.assertEqual(sent["sector_rotation"]["state"], "DEFENSIVE")
        self.assertEqual(sent["qualitative_grounding"]["SPY"]["headline"], "Fed holds")
        self.assertEqual(sent["market_status"], "OPEN")
        self.assertEqual(sent["tickers"][0]["session_change_pct"], -1.5)


class TestReaders(unittest.TestCase):
    def test_unreadable_trade_journal_is_unknown_not_empty(self):
        service = MagicMock()
        service.list_trades.side_effect = RuntimeError("locked")
        with patch.object(web_server, "get_persistence_service", return_value=service):
            self.assertIsNone(web_server._recent_trades_for_council())

    def test_command_line_packet_has_the_same_sections(self):
        service = MagicMock()
        service.get_decision_log.return_value = LOG
        service.list_trades.side_effect = RuntimeError("locked")
        logs = []
        with patch("persistence.get_persistence_service", return_value=service), \
             patch("alert_monitor.ALERT_MONITOR.get_dashboard_payload", return_value={}), \
             patch("sector_rotation.council_summary", return_value={"state": "NEUTRAL"}):
            out = main._dashboard_sections({"tickers": [{"ticker": "AAA"}], "qualitative_grounding": NEWS}, logs.append)
        self.assertEqual(out["decision_log"][0]["ticker"], "AAA")
        self.assertIn("AAA", out["qualitative_grounding"])
        self.assertEqual(out["sector_rotation"]["state"], "NEUTRAL")
        self.assertIsNone(out["recent_trades"])
        self.assertTrue(logs)

    def test_news_is_the_last_optional_section_dropped_when_a_prompt_is_too_long(self):
        self.assertEqual(prompt_budget.DATA_PACKET_SHED_ORDER[-1], "qualitative_grounding")


class TestFullSizePrompt(unittest.TestCase):
    """A new chat with full news, alerts and trades. Sizes marked "logged" are from real chats on 24 December 2026."""

    INSTRUCTION_BYTES = 30_742  # logged
    ANALYTICS_BYTES = 36_306  # logged, evening
    BUSY_ANALYTICS_BYTES = 41_251  # logged, market hours
    OTHER_BYTES = 8_000  # logged: SSoT, rates, sector rotation, decisions, fx

    def _packet(self, analytics_bytes=ANALYTICS_BYTES):
        symbols = [f"TK{i:02d}" for i in range(20)]
        levels = [{"ratio": 1.0 + i, "label": f"{1 + i}.618 Golden Peak Target (T2)", "price": 117.51 + i, "distance_pct": 10.54}
                  for i in range(10)]
        fib = {**{f"field_name_{i}": 116.96 for i in range(22)}, "levels": levels}
        rows = [{"ticker": s, "price": 119.123456789, "price_validity": "ACTIONABLE", "freshness": "CURRENT",
                 "observation_time": "2026-12-24T20:59:59Z", "retrieval_time": "2026-12-24T21:00:10.123456Z",
                 "vwap": 118.123456789, "distance_from_vwap": 0.846560846, "rvol": 1.234567890123, "ma_50": 101.123456789,
                 "gamma_flip_price": 115.0, "avg_dollar_volume_5d": 556387422.31, "fib_forecast": fib} for s in symbols]
        tickers, _, lessons = web_server._compact_data_packet_for_llm(
            assemble_slim_tickers(rows), None, [{"id": i, "lesson": "L" * 300} for i in range(10)])
        news = {s: {"headline": "H" * 200, "summary": "S" * 600, "catalyst_type": "EARNINGS", "sentiment_score": 0.5,
                    "processed_at": CHECKED_JUST_NOW} for s in symbols[:13]}
        alerts = {
            "rules": [{"ticker": "TK01", "metric": "price", "op": "crosses_above", "target": 123.45,
                       "label": "Predicted Daily Peak Sell - price reached", "source": "sentinel"}] * 60,
            "events": [{"ticker": "TK01", "label": "News political torque 9", "severity": "critical", "source": "news_monitor",
                        "triggered_at_utc": CHECKED_JUST_NOW, "message": "M" * 400, "acknowledged": True}] * 50,
        }
        trade = {"ticker": "TK01", "side": "SELL", "shares": Decimal("1062"), "price_usd": Decimal("119.1234"),
                 "executed_at_utc": "2026-12-24T16:38:25Z", "realized_pnl_eur": Decimal("1234.56")}
        profile = TestTimingAndBuyback.PROFILE
        return {
            "tickers": tickers,
            "ssot": {"filler": "x" * self.OTHER_BYTES},
            "precomputed_analytics": {"positions": "x" * analytics_bytes},
            "trade_lessons": lessons,
            "qualitative_grounding": council_context.news_grounding(news, rows),
            "recent_trades": council_context.recent_trades([trade] * 50),
            "alerts": council_context.alert_summary(alerts),
            "intraday_timing": council_context.intraday_timing({s: profile for s in symbols[:12]}),
        }

    def test_fits_the_limit_with_every_new_section_intact(self):
        self._check(self._packet(), ("tickers", "ssot", "precomputed_analytics", "alerts", "recent_trades", "qualitative_grounding"))

    def test_busy_market_hours_chat_still_keeps_the_news_and_positions(self):
        packet = self._packet(self.BUSY_ANALYTICS_BYTES)
        packet["intraday_1m_structure"] = {"filler": "x" * 900}  # logged
        packet["buyback_checks"] = {"filler": "x" * 3_000}
        self._check(packet, ("tickers", "ssot", "precomputed_analytics", "qualitative_grounding"))

    def _check(self, packet, kept):
        with open(os.path.join(os.path.dirname(__file__), "..", "gem_trading_rules", "rules.md"), encoding="utf-8") as f:
            rules = f.read()
        system = "I" * self.INSTRUCTION_BYTES + f"\n\n{agent_framework._KB_MARKER}\n{rules}\n\nAvailable Tools:\n- tool_a"
        prompt = "```json\n" + json.dumps(packet, separators=(",", ":")) + "\n```\n[END_DATA_PACKET]\n[USER_QUERY]: review"
        agent_framework.drain_data_packet_shed_events()
        with patch.object(agent_framework.llm_logger, "error"):
            final = agent_framework._build_bounded_prompt_unlogged("AOI", system, prompt)
        self.assertTrue(all(e["fitted"] for e in agent_framework.drain_data_packet_shed_events()))
        self.assertLessEqual(len(final.encode("utf-8")), prompt_budget.MAX_AGY_STDIN_BYTES)
        self.assertNotIn("TRUNCATED", final)
        self.assertNotIn(prompt_budget._RULES_COMPACTED_NOTE, final)
        end = final.rfind("\n```\n[END_DATA_PACKET]")
        sent = json.loads(final[final.rfind("```json\n", 0, end) + 8:end])
        for key in kept:
            self.assertEqual(sent[key], packet[key], key)


if __name__ == "__main__":
    unittest.main()
