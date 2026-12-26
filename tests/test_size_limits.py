"""Merton size limits: Research page only, and never built from past gains."""

import os
import sys
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))

import fetch_stocks
import size_limits
import web_server

DAYS = 400
_RNG = np.random.default_rng(7)
MARKET = _RNG.normal(0, 0.01, DAYS)
NOISE = _RNG.normal(0, 0.02, DAYS)


def _history(returns):
    index = pd.bdate_range("2025-01-01", periods=len(returns), tz="UTC")
    return pd.DataFrame({"Close": 100 * np.cumprod(1 + np.asarray(returns))}, index=index)


def _pos(ticker, value):
    return {"ticker": ticker, "valuation": {"market_value_usd": value}}


HISTORY = {
    "SPY": _history(MARKET),
    "AAA": _history(1.5 * MARKET + NOISE),
    "WILD": _history(1.5 * MARKET + 3 * NOISE),
    "ANTI": _history(-MARKET),
    "NEW": _history(MARKET).tail(size_limits.MIN_SESSIONS),
}


class TestSizeLimits(unittest.TestCase):
    def limits(self, positions, cash=0.0, history=HISTORY):
        return size_limits.compute_size_limits(positions, history, cash)

    def test_limit_follows_the_formula(self):
        row = self.limits([_pos("AAA", 100)])["holdings"][0]
        returns = 1.5 * MARKET[1:] + NOISE[1:]
        beta = np.cov(returns, MARKET[1:])[0, 1] / MARKET[1:].var(ddof=1)
        expected = beta * 0.05 / (3 * returns.var(ddof=1) * 252) * 100
        self.assertAlmostEqual(row["limit_pct"], expected, delta=0.06)
        self.assertAlmostEqual(row["beta"], beta, delta=0.006)
        self.assertEqual(row["sessions"], DAYS - 1)

    def test_past_gains_do_not_raise_the_limit_but_bigger_swings_lower_it(self):
        drifting = {**HISTORY, "UP": _history(1.5 * MARKET + NOISE + 0.005)}
        rows = {r["ticker"]: r["limit_pct"] for r in
                self.limits([_pos("AAA", 1), _pos("UP", 1), _pos("WILD", 1)], history=drifting)["holdings"]}
        self.assertAlmostEqual(rows["UP"], rows["AAA"], delta=0.11)
        self.assertLess(rows["WILD"], rows["AAA"] / 3)

    def test_stock_that_moves_against_the_market_gets_zero(self):
        self.assertEqual(self.limits([_pos("ANTI", 1)])["holdings"][0]["limit_pct"], 0.0)

    def test_short_history_is_named_not_guessed(self):
        out = self.limits([_pos("AAA", 1), _pos("NEW", 1), _pos("NONE", 1)])
        self.assertEqual(out["not_measured"], ["NEW", "NONE"])
        self.assertFalse(self.limits([_pos("NEW", 1)])["available"])
        self.assertFalse(self.limits([_pos("AAA", 1)], history={"AAA": HISTORY["AAA"]})["available"])

    def test_current_share_counts_cash_and_every_holding(self):
        rows = {r["ticker"]: r for r in self.limits([_pos("AAA", 300), _pos("NEW", 100)], cash=600.0)["holdings"]}
        self.assertEqual(rows["AAA"]["current_pct"], 30.0)
        for positions, cash in (([_pos("AAA", 300)], None), ([_pos("AAA", 300), _pos("WILD", None)], 600.0)):
            self.assertTrue(all(r["current_pct"] is None for r in self.limits(positions, cash)["holdings"]))

    def test_furthest_above_its_limit_comes_first(self):
        rows = self.limits([_pos("AAA", 10), _pos("WILD", 90)])["holdings"]
        self.assertEqual([r["ticker"] for r in rows], ["WILD", "AAA"])

    def test_unknown_cash_or_rate_is_none_not_zero(self):
        self.assertAlmostEqual(size_limits.cash_in_usd({"unallocated_cash_eur": "100"}, {"rate": "1.10"}), 110.0)
        self.assertAlmostEqual(size_limits.cash_in_usd({"mutable_state": {"unallocated_cash_eur": "100"}}, {"rate": "1.10"}), 110.0)
        for ssot, fx in (({}, {"rate": "1.1"}), ({"unallocated_cash_eur": "100"}, {"rate": None}), (None, None)):
            self.assertIsNone(size_limits.cash_in_usd(ssot, fx))


class TestSizeLimitsStayOnThePage(unittest.TestCase):
    def test_page_gets_the_limits_and_the_shared_analytics_do_not(self):
        bundle = {"positions": [_pos("AAA", 100)]}
        context = ({}, {"unallocated_cash_eur": "0"}, {"rate": "1.1"}, None)
        with patch.object(web_server, "_load_live_analytics_context", return_value=context), \
             patch.object(web_server.ANALYTICS_ENGINE, "evaluate", return_value=bundle), \
             patch.object(web_server, "_maybe_record_regime_hmm_alert"), \
             patch.object(fetch_stocks.cache, "history", HISTORY):
            page = web_server.get_precomputed_analytics()
            council = web_server._with_event_reactions(web_server._with_portfolio_risk(bundle), next_event_only=True)
        self.assertEqual(page["size_limits"]["holdings"][0]["ticker"], "AAA")
        self.assertNotIn("size_limits", council)
        self.assertNotIn("size_limits", bundle)


if __name__ == "__main__":
    unittest.main()
