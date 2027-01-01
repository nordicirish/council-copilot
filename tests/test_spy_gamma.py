"""The age of the SPY gamma reading in the Council's data (information only; it gates nothing)."""

import json
import os
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "python")))

import agent_framework
import fetch_stocks
import tools
from analytics_engine import ANALYTICS_ENGINE, spy_gamma_reading_for
from spy_gamma import GEX_MAX_AGE_SECONDS, epoch_to_utc_iso

NOW = datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc)
NOW_TS = NOW.timestamp()


def _spy(posture="SHORT_GAMMA", gex=-1.2, age_sec=60.0, **extra):
    row = {"ticker": "SPY", "price": 600.0, "price_validity": "VALID", "freshness": "CURRENT",
           "dealer_posture": posture, "net_gex_total": gex}
    if age_sec is not None:
        row["gex_fetched_at_utc"] = epoch_to_utc_iso(NOW_TS - age_sec)
    return {**row, **extra}


def _bundle(row):
    return ANALYTICS_ENGINE.evaluate({"status": "OPEN", "tickers": [row]}, ssot={}, ny_dt=NOW)


class TestReading(unittest.TestCase):
    def test_status_age_and_note(self):
        limit = GEX_MAX_AGE_SECONDS
        for row, status, age in (
            (_spy(age_sec=60), "CURRENT", 1),
            (_spy(age_sec=limit - 1), "CURRENT", 29),
            (_spy(age_sec=limit), "OLD", 30),
            (_spy("LONG_GAMMA", 1.2, age_sec=7200), "OLD", 120),
            (_spy(age_sec=-30), "CURRENT", 0),
            (_spy(age_sec=-3600), "UNKNOWN_AGE", None),
            (_spy(age_sec=None), "UNKNOWN_AGE", None),
            (_spy(gex_fetched_at_utc="not a time"), "UNKNOWN_AGE", None),
            (_spy("NEUTRAL", 0.0), "MISSING", None),
        ):
            with self.subTest(row=row):
                reading = spy_gamma_reading_for([{"ticker": "QQQ"}, None, row], "OPEN", NOW_TS)
                self.assertEqual((reading["status"], reading["age_minutes"]), (status, age))
                self.assertEqual(reading["as_of_utc"] is None, age is None)
                self.assertEqual(reading["max_age_minutes"], 30)
                self.assertEqual("note" in reading, status != "CURRENT")

    def test_no_spy_row_is_missing(self):
        for rows in (None, [], [{"ticker": "QQQ", "dealer_posture": "LONG_GAMMA", "net_gex_total": 1}]):
            self.assertEqual(spy_gamma_reading_for(rows, "OPEN", NOW_TS)["status"], "MISSING")

    def test_unusable_fetch_times_publish_no_time(self):
        for bad in (None, True, 0, -5, "x", float("nan"), float("inf"), 1e30):
            self.assertIsNone(epoch_to_utc_iso(bad))

    def test_limit_is_the_feeds_own(self):
        self.assertEqual(fetch_stocks.GEX_REFRESH_TTL_SECONDS, GEX_MAX_AGE_SECONDS)


class TestCouncilData(unittest.TestCase):
    def test_age_never_changes_the_veto(self):
        def decisions(row):
            bundle = _bundle(row)
            regime = {k: v for k, v in bundle["regime"].items() if k != "spy_gamma_reading"}
            return bundle["regime"]["spy_gamma_reading"]["status"], regime, bundle["global_vetoes"]

        for posture, gex, frozen in (("SHORT_GAMMA", -1.2, True), ("LONG_GAMMA", 1.2, False)):
            fresh, old, unknown = (decisions(_spy(posture, gex, age_sec=a)) for a in (60, 7200, None))
            self.assertEqual([x[0] for x in (fresh, old, unknown)], ["CURRENT", "OLD", "UNKNOWN_AGE"])
            self.assertEqual(fresh[1:], old[1:])
            self.assertEqual(fresh[1:], unknown[1:])
            self.assertEqual("MANDATE_48" in {v["rule_id"] for v in old[2]}, frozen)

    def test_gamma_the_veto_ignored_is_never_current(self):
        for age, minutes in ((600, 10), (None, None)):
            row = _spy(age_sec=age, freshness="STALE", price_validity="STALE")
            bundle = _bundle(row)
            reading = bundle["regime"]["spy_gamma_reading"]
            self.assertNotIn("MANDATE_48", {v["rule_id"] for v in bundle["global_vetoes"]})
            self.assertEqual((reading["status"], reading["age_minutes"]), ("NOT_USED", minutes))
            self.assertIn("do not report the check as clear", reading["note"])
            frozen = fetch_stocks.freeze_snapshot({"tickers": [row]})["tickers"]
            self.assertEqual(spy_gamma_reading_for(frozen, "OPEN", NOW_TS), reading)

    def test_engine_replies_carry_it(self):
        state = {"status": "OPEN", "tickers": [_spy(age_sec=7200)]}
        regime = json.loads(ANALYTICS_ENGINE.format_regime_engine_response(state, ssot={}, ny_dt=NOW))
        gex = json.loads(ANALYTICS_ENGINE.format_gex_engine_response(state, ssot={}, ny_dt=NOW))
        self.assertEqual(regime["SPY_Gamma_Reading"]["status"], "OLD")
        self.assertEqual(gex["spy_gamma_reading"], regime["SPY_Gamma_Reading"])

    def test_rule_enforcer_shows_it_beside_an_unchanged_verdict(self):
        def reply(row):
            state = {"status": "OPEN", "tickers": [row]}
            out = json.loads(ANALYTICS_ENGINE.format_rule_enforcer_response(state, ssot={}, ny_dt=NOW))
            return out.pop("spy_gamma_reading"), out

        for posture, gex, verdict in (("LONG_GAMMA", 1.2, "CLEAR"), ("SHORT_GAMMA", -1.2, "VETO")):
            fresh, rest = reply(_spy(posture, gex, age_sec=60))
            self.assertEqual((fresh["status"], rest["verdict"]), ("CURRENT", verdict))
            for age, status in ((7200, "OLD"), (None, "UNKNOWN_AGE")):
                reading, other = reply(_spy(posture, gex, age_sec=age))
                self.assertEqual(reading["status"], status)
                self.assertIn("note", reading)
                self.assertEqual(other, rest)
        self.assertEqual(reply(_spy("NEUTRAL", 0.0))[0]["status"], "MISSING")

    def test_market_data_tool_carries_it(self):
        with patch.object(fetch_stocks, "GLOBAL_STATE", {"status": "OPEN"}), patch.object(
            fetch_stocks, "get_global_state_snapshot", return_value={"status": "OPEN", "tickers": [_spy(age_sec=None)]}
        ):
            self.assertEqual(json.loads(tools.get_market_data())["spy_gamma_reading"]["status"], "UNKNOWN_AGE")

    def test_gex_subagent_keeps_it_when_its_context_is_trimmed(self):
        prompts = []

        def fake_generate(prompt, instruction, mode, tools=None, timeout=None, model_name=None, runner=None):
            prompts.append(prompt)
            return SimpleNamespace(text="ok")

        fw = agent_framework.AgentFramework()
        fw.generate_response_with_fallback = fake_generate
        agent = fw.create_agent_tool("GEX Engine", "engine_instructions/gex_engine.md", mode="FAST")
        reading = spy_gamma_reading_for([_spy(age_sec=7200)], "OPEN", NOW_TS)
        context = agent_framework.build_subagent_prehydration_json([_spy()], {"cash": "1"}, "OPEN", spy_gamma_reading=reading)
        token = agent_framework.set_active_council_context({"market_snapshot_json": context})
        try:
            agent("Assess SPY gamma")
        finally:
            agent_framework.reset_active_council_context(token)
        sent = json.loads(prompts[0].split("```json\n")[1].split("\n```")[0])
        self.assertEqual(sent["spy_gamma_reading"], reading)
        self.assertNotIn("spy_gamma_reading", json.loads(agent_framework.build_subagent_prehydration_json([], {}, "OPEN")))


if __name__ == "__main__":
    unittest.main()
