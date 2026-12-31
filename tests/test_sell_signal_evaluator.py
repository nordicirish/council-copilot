"""
Unit tests for Sell Signals vs Actual Holding Performance Evaluator
(Executed Sells, Council Sell/Trim Calls, Alert Sell Triggers, multi-horizon
counterfactuals, Followed/Ignored cross-linking, Re-entry detection, and
balance-redacted Daily Review evidence).
"""

from datetime import date, timedelta
from decimal import Decimal
import os
import sys
import unittest

import pandas as pd

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_PY_DIR = os.path.join(_REPO_ROOT, "python")
if _PY_DIR not in sys.path:
    sys.path.insert(0, _PY_DIR)
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

from decision_backtester import _FORBIDDEN_EVIDENCE_KEYS, _contains_forbidden_evidence_key
import sell_signal_evaluator as sse


def _make_bars(start_date: date, closes: list[float], highs=None, lows=None) -> pd.DataFrame:
    dates = []
    cur = start_date
    while len(dates) < len(closes):
        if cur.weekday() < 5:
            dates.append(cur)
        cur += timedelta(days=1)
    idx = pd.to_datetime(dates)
    h = highs if highs is not None else [c * 1.02 for c in closes]
    lo = lows if lows is not None else [c * 0.98 for c in closes]
    return pd.DataFrame({"Open": closes, "High": h, "Low": lo, "Close": closes, "Volume": [1_000_000] * len(closes)}, index=idx)


class TestSellSignalEvaluator(unittest.TestCase):
    def setUp(self):
        # 25 weekday sessions starting 2026-10-05
        # NVDA drops from $120 -> $100 at +5D -> $90 at +10D -> $85 at +20D (GOOD SELL!)
        nvda_closes = [120.0] + [116.0, 112.0, 108.0, 104.0, 100.0] + [98.0, 96.0, 94.0, 92.0, 90.0] + [89.0] * 9 + [85.0] + [84.0] * 4
        # AMD rallies from $100 -> $105 at +5D -> $115 at +10D -> $130 at +20D (MISSED UPSIDE!)
        amd_closes = [100.0] + [101.0, 102.0, 103.0, 104.0, 105.0] + [107.0, 109.0, 111.0, 113.0, 115.0] + [120.0] * 9 + [130.0] + [132.0] * 4
        # SPY rises steadily 500 -> 510 (+2%)
        spy_closes = [500.0 + i * 0.5 for i in range(len(nvda_closes))]

        self.bars = {
            "NVDA": _make_bars(date(2026, 10, 5), nvda_closes),
            "AMD": _make_bars(date(2026, 10, 5), amd_closes),
            "SPY": _make_bars(date(2026, 10, 5), spy_closes),
        }

    def _provider(self, sym: str):
        return self.bars.get(sym.upper())

    def test_executed_sell_good_sell_with_exact_impact_and_reentry(self):
        trades = [
            {
                "trade_id": "1" * 32,
                "ticker": "NVDA",
                "side": "SELL",
                "shares": Decimal("10"),
                "price_usd": Decimal("120.00"),
                "fee": Decimal("11.00"),
                "fee_currency": "EUR",
                "eurusd_rate": Decimal("1.10"),
                "realized_pnl_eur": Decimal("150.00"),
                "executed_at_utc": "2026-10-05T15:00:00Z",
                "note": "Trim on strength",
            },
            {
                "trade_id": "2" * 32,
                "ticker": "NVDA",
                "side": "BUY",
                "shares": Decimal("10"),
                "price_usd": Decimal("96.00"),
                "fee": Decimal("5.00"),
                "fee_currency": "EUR",
                "eurusd_rate": Decimal("1.10"),
                "executed_at_utc": "2026-10-14T15:00:00Z",
            },
        ]

        res = sse.evaluate_sell_signals(
            trades=trades,
            decision_log=[],
            history_provider=self._provider,
            live_fx_rate=Decimal("1.10"),
            source_filter="EXECUTED_SELL",
            primary_horizon="20d",
        )
        self.assertEqual(res["returned_count"], 1)
        sig = res["signals"][0]
        self.assertEqual(sig["source"], "EXECUTED_SELL")
        self.assertEqual(sig["execution_status"], "EXECUTED")

        # +5D: NVDA dropped 120 -> 100 (-16.67%) -> Saved +16.67%
        h5 = sig["horizons"]["5d"]
        self.assertEqual(h5["verdict"], "GOOD_SELL")
        self.assertAlmostEqual(h5["stock_return_pct"], -16.67, places=2)
        self.assertAlmostEqual(h5["saved_or_missed_pct"], 16.67, places=2)
        # Net USD impact = (120 - 100) * 10 - (11 EUR * 1.10 = $12.10) = $187.90 saved!
        self.assertAlmostEqual(h5["net_impact_usd"], 187.90, places=2)

        # +20D: NVDA dropped 120 -> 85 (-29.17%), +60D is PENDING
        self.assertEqual(sig["horizons"]["20d"]["verdict"], "GOOD_SELL")
        self.assertEqual(sig["horizons"]["60d"]["status"], "PENDING")

        # Re-entry detected at $96 (-20% cheaper than $120 sell)
        self.assertIsNotNone(sig["reentry"])
        self.assertTrue(sig["reentry"]["bought_cheaper"])
        self.assertAlmostEqual(sig["reentry"]["diff_vs_sell_pct"], -20.0, places=2)

    def test_council_and_alert_sell_signals_followed_vs_ignored_and_missed_upside(self):
        trades = [
            {
                "trade_id": "a" * 32,
                "ticker": "NVDA",
                "side": "SELL",
                "shares": Decimal("5"),
                "price_usd": Decimal("120.00"),
                "eurusd_rate": Decimal("1.10"),
                "executed_at_utc": "2026-10-06T15:00:00Z",  # 1 day after Council TRIM
            },
        ]
        decision_log = [
            {
                "session_id": "s-1",
                "ticker": "NVDA",
                "action_proposed": "TRIM NVDA",
                "decision_outcome": "RECOMMENDED",
                "votes": {"price": 120.0},
                "timestamp_utc": "2026-10-05T14:00:00Z",
            },
            {
                "session_id": "s-2",
                "ticker": "AMD",
                "action_proposed": "TRIM AMD",
                "decision_outcome": "ALERT_FIRED",
                "votes": {
                    "source": "alert_sentinel",
                    "alert_source": "analytics",
                    "rule_id": "mandate:trailing_stop",
                    "label": "Trailing Stop",
                    "price": 100.0,
                },
                "timestamp_utc": "2026-10-05T14:30:00Z",
            },
        ]

        res = sse.evaluate_sell_signals(
            trades=trades,
            decision_log=decision_log,
            history_provider=self._provider,
            source_filter="ALL",
            primary_horizon="20d",
        )
        self.assertEqual(res["returned_count"], 3)
        by_src = {s["source"]: s for s in res["signals"]}
        # Council NVDA TRIM was followed by the Oct 6 executed sell
        self.assertEqual(by_src["COUNCIL_SELL"]["execution_status"], "FOLLOWED")
        self.assertEqual(by_src["COUNCIL_SELL"]["linked_trade_id"], "a" * 32)
        self.assertEqual(by_src["COUNCIL_SELL"]["horizons"]["20d"]["verdict"], "GOOD_SELL")

        # Alert AMD TRIM was ignored, and AMD rallied 100 -> 130 (+30%) -> MISSED_UPSIDE
        self.assertEqual(by_src["ALERT_SELL"]["execution_status"], "IGNORED")
        self.assertEqual(by_src["ALERT_SELL"]["horizons"]["20d"]["verdict"], "MISSED_UPSIDE")
        self.assertAlmostEqual(by_src["ALERT_SELL"]["horizons"]["20d"]["saved_or_missed_pct"], -30.0, places=2)
        self.assertGreater(by_src["ALERT_SELL"]["max_upside_missed_pct"], 30.0)

        # Followed vs Ignored summary splits cleanly and exposes every horizon
        self.assertEqual(res["followed_vs_ignored"]["followed"]["total_signals"], 1)
        self.assertEqual(res["followed_vs_ignored"]["ignored"]["total_signals"], 1)
        self.assertIn("followed_vs_ignored_by_horizon", res)
        self.assertEqual(set(res["followed_vs_ignored_by_horizon"].keys()), {"5d", "10d", "20d", "60d", "current"})

    def test_post_sell_split_with_live_quote_does_not_double_adjust(self):
        """Regression: 10:1 post-sell split ($1000 sold -> $110 post-split live) must score as +10% MISSED_UPSIDE, -$1000."""
        dates = [date(2026, 10, 5), date(2026, 10, 6), date(2026, 10, 7)]
        split_df = pd.DataFrame(
            {
                "Open": [1000.0, 105.0, 108.0],
                "High": [1010.0, 107.0, 110.0],
                "Low": [990.0, 104.0, 107.0],
                "Close": [1000.0, 105.0, 108.0],
                "Adj Close": [100.0, 105.0, 108.0],  # 10:1 split after Oct 5 -> adj_ratio = 0.1 at anchor
                "Volume": [1_000_000, 10_000_000, 10_000_000],
            },
            index=pd.to_datetime(dates),
        )
        spy_df = _make_bars(date(2026, 10, 5), [500.0, 501.0, 502.0])
        trades = [
            {
                "trade_id": "7" * 32,
                "ticker": "NVDA",
                "side": "SELL",
                "shares": Decimal("10"),
                "price_usd": Decimal("1000.00"),
                "eurusd_rate": Decimal("1.10"),
                "executed_at_utc": "2026-10-05T15:00:00Z",
            },
        ]
        res = sse.evaluate_sell_signals(
            trades=trades,
            decision_log=[],
            history_provider=lambda s: {"NVDA": split_df, "SPY": spy_df}.get(s.upper()),
            live_prices={"NVDA": 110.0, "SPY": 505.0},
            live_fx_rate=Decimal("1.10"),
            source_filter="EXECUTED_SELL",
            primary_horizon="current",
        )
        sig = res["signals"][0]
        cur = sig["horizons"]["current"]
        self.assertTrue(cur["is_live"])
        self.assertEqual(cur["verdict"], "MISSED_UPSIDE")
        self.assertAlmostEqual(cur["stock_return_pct"], 10.0, places=2)
        self.assertAlmostEqual(cur["saved_or_missed_pct"], -10.0, places=2)
        self.assertAlmostEqual(cur["net_impact_usd"], -1000.0, places=2)
        self.assertAlmostEqual(sig["max_upside_missed_pct"], 10.0, places=2)
        self.assertLess(sig["max_drop_avoided_pct"], 0.0)

    def test_review_summary_is_strictly_balance_redacted(self):
        trades = [
            {
                "trade_id": "9" * 32,
                "ticker": "AMD",
                "side": "SELL",
                "shares": Decimal("25"),
                "price_usd": Decimal("100.00"),
                "fee": Decimal("9.00"),
                "fee_currency": "EUR",
                "eurusd_rate": Decimal("1.10"),
                "realized_pnl_eur": Decimal("400.00"),
                "executed_at_utc": "2026-10-05T15:00:00Z",
                "note": "Personal secret note $2500",
            },
        ]
        summary = sse.summarize_sell_signals_for_review(
            trades=trades,
            decision_log=[],
            history_provider=self._provider,
        )
        self.assertTrue(summary["redacted"])
        self.assertIsNone(_contains_forbidden_evidence_key(summary))
        serialized = str(summary)
        self.assertNotIn("net_impact_usd", serialized)
        self.assertNotIn("net_impact_eur", serialized)
        self.assertNotIn("realized_pnl_eur", serialized)
        self.assertNotIn("Personal secret note", serialized)
        self.assertNotIn("9" * 32, serialized)
        self.assertEqual(summary["by_horizon"]["20d"]["missed_upside_count"], 1)
        self.assertEqual(len(summary["top_premature_tickers_current"]), 1)

        # Winning sells (NVDA fell after sell) must NOT appear under top_premature_*
        good_only = sse.summarize_sell_signals_for_review(
            trades=[{
                "trade_id": "8" * 32,
                "ticker": "NVDA",
                "side": "SELL",
                "shares": Decimal("5"),
                "price_usd": Decimal("120.00"),
                "eurusd_rate": Decimal("1.10"),
                "executed_at_utc": "2026-10-05T15:00:00Z",
            }],
            decision_log=[],
            history_provider=self._provider,
        )
        self.assertEqual(good_only["top_premature_rules_current"], [])
        self.assertEqual(good_only["top_premature_tickers_current"], [])


if __name__ == "__main__":
    unittest.main()
