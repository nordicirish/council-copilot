"""Unit tests for institutional Order Blocks & Bloomberg-style VAP S/R engine."""

import os
import sys
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "python"))
sys.path.insert(1, ROOT)

import order_blocks  # noqa: E402
import web_server  # noqa: E402

NY_TZ = ZoneInfo("America/New_York")


def _make_df(rows, start="2026-10-01", freq="B"):
    idx = pd.date_range(start=start, periods=len(rows), freq=freq, tz=NY_TZ)
    return pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"], index=idx)


def _bullish_bos_rows(vol_impulse=400_000, after_rows=None):
    """Build a clean swing high at bar 4 ($10.60), pullback to bearish origin candle at bar 10
    ($10.20->$9.90), followed by a >1.5x ATR bullish BOS displacement above $10.60."""
    rows = [
        (10.00, 10.20, 9.90, 10.10, 100_000),  # 0
        (10.10, 10.30, 10.00, 10.20, 100_000),  # 1
        (10.20, 10.35, 10.10, 10.30, 100_000),  # 2
        (10.30, 10.45, 10.20, 10.40, 100_000),  # 3
        (10.40, 10.60, 10.30, 10.50, 100_000),  # 4 <- swing high ($10.60)
        (10.45, 10.50, 10.25, 10.30, 100_000),  # 5
        (10.30, 10.40, 10.15, 10.20, 100_000),  # 6
        (10.20, 10.30, 10.05, 10.15, 100_000),  # 7
        (10.15, 10.25, 10.00, 10.10, 100_000),  # 8
        (10.10, 10.25, 10.05, 10.20, 100_000),  # 9
        (10.20, 10.25, 9.85, 9.90, 120_000),    # 10 <- bearish origin candle (OB: 9.85-10.25)
        (9.95, 10.95, 9.90, 10.85, vol_impulse),  # 11 <- bullish BOS + >1.5x ATR displacement
        (10.85, 11.20, 10.75, 11.10, 150_000),  # 12
        (11.10, 11.25, 10.90, 11.00, 110_000),  # 13
    ]
    if after_rows:
        rows.extend(after_rows)
    return rows


def _bearish_bos_rows(vol_impulse=400_000, after_rows=None):
    """Build a swing low at bar 4 ($9.40), bounce to bullish origin candle at bar 10 ($9.80->$10.10),
    followed by a >1.5x ATR bearish BOS displacement below $9.40."""
    rows = [
        (10.00, 10.10, 9.80, 9.90, 100_000),   # 0
        (9.90, 10.00, 9.70, 9.80, 100_000),    # 1
        (9.80, 9.90, 9.65, 9.70, 100_000),     # 2
        (9.70, 9.80, 9.55, 9.60, 100_000),     # 3
        (9.60, 9.70, 9.40, 9.50, 100_000),     # 4 <- swing low ($9.40)
        (9.55, 9.75, 9.50, 9.70, 100_000),     # 5
        (9.70, 9.85, 9.60, 9.80, 100_000),     # 6
        (9.80, 9.95, 9.70, 9.85, 100_000),     # 7
        (9.85, 10.00, 9.75, 9.90, 100_000),    # 8
        (9.90, 9.95, 9.75, 9.80, 100_000),     # 9
        (9.80, 10.15, 9.75, 10.10, 120_000),   # 10 <- bullish origin candle (OB: 9.75-10.15)
        (10.05, 10.10, 9.05, 9.15, vol_impulse),  # 11 <- bearish BOS + >1.5x ATR displacement
        (9.15, 9.25, 8.80, 8.90, 150_000),     # 12
        (8.90, 9.10, 8.75, 9.00, 110_000),     # 13
    ]
    if after_rows:
        rows.extend(after_rows)
    return rows


class TestOrderBlocksEngine(unittest.TestCase):
    def test_detects_fresh_bullish_and_bearish_order_blocks_with_volume_filter(self):
        bull_zones = order_blocks.detect_order_blocks(_make_df(_bullish_bos_rows()), tf="1d")
        self.assertEqual(len(bull_zones), 1)
        z = bull_zones[0]
        self.assertEqual(z["kind"], "BULLISH")
        self.assertEqual(z["status"], "FRESH")
        self.assertAlmostEqual(z["low"], 9.85, places=2)
        self.assertAlmostEqual(z["high"], 10.25, places=2)
        self.assertGreaterEqual(z["vol_ratio"], 1.5)

        bear_zones = order_blocks.detect_order_blocks(_make_df(_bearish_bos_rows()), tf="1d")
        self.assertEqual(len(bear_zones), 1)
        zb = bear_zones[0]
        self.assertEqual(zb["kind"], "BEARISH")
        self.assertEqual(zb["status"], "FRESH")
        self.assertAlmostEqual(zb["low"], 9.75, places=2)
        self.assertAlmostEqual(zb["high"], 10.15, places=2)

        # Low-volume impulse (< 1.5x avg vol) must be filtered out
        weak_bull = order_blocks.detect_order_blocks(_make_df(_bullish_bos_rows(vol_impulse=110_000)), tf="1d")
        self.assertEqual(weak_bull, [])

    def test_mitigation_lifecycle_fresh_to_tested_to_breaker_and_retire(self):
        # 1. Wick into [9.85, 10.25] and close above -> TESTED
        tested_df = _make_df(_bullish_bos_rows(after_rows=[
            (10.80, 10.90, 10.10, 10.60, 100_000),  # 14: touches zone and holds
        ]))
        zones_tested = order_blocks.detect_order_blocks(tested_df, tf="1d")
        self.assertEqual(len(zones_tested), 1)
        self.assertEqual(zones_tested[0]["status"], "TESTED")
        self.assertEqual(zones_tested[0]["touches"], 1)

        # 2. Close below 9.85 on high volume (>=1.5x avg) -> flips to BEARISH BREAKER
        breaker_df = _make_df(_bullish_bos_rows(after_rows=[
            (10.80, 10.90, 10.10, 10.60, 100_000),  # 14: tested
            (10.40, 10.45, 9.50, 9.60, 450_000),    # 15: high-vol break -> BEARISH BREAKER
        ]))
        zones_brk = order_blocks.detect_order_blocks(breaker_df, tf="1d")
        breakers = [z for z in zones_brk if z["status"] == "BREAKER"]
        self.assertEqual(len(breakers), 1)
        self.assertEqual(breakers[0]["kind"], "BEARISH")
        self.assertAlmostEqual(breakers[0]["low"], 9.85, places=2)
        self.assertAlmostEqual(breakers[0]["high"], 10.25, places=2)

        # 3. Close below 9.85 on low volume -> retired (MITIGATED)
        mitigated_df = _make_df(_bullish_bos_rows(after_rows=[
            (10.40, 10.45, 9.50, 9.60, 80_000),     # 14: weak-vol break -> retired
        ]))
        self.assertEqual(order_blocks.detect_order_blocks(mitigated_df, tf="1d"), [])

    def test_compute_vap_levels_and_prior_day_exclusion(self):
        rows = []
        # 15 sessions trading around $20 with heavy volume concentrated near $20.00-$20.50
        for i in range(15):
            if i < 10:
                rows.append((20.00, 20.50, 19.90, 20.20, 500_000))
            else:
                rows.append((21.00, 22.00, 20.80, 21.50, 100_000))
        # Add an incomplete "today" bar (2026-10-22) that should be excluded from PDH/PDL
        rows.append((21.60, 23.00, 21.50, 22.80, 50_000))
        df = _make_df(rows, start="2026-10-01", freq="B")
        today_dt = df.index[-1].to_pydatetime()

        vap = order_blocks.compute_vap_levels(df, ny_dt=today_dt)
        self.assertAlmostEqual(vap["pdh"], 22.00, places=2)  # from iloc[-2], not today's 23.00
        self.assertAlmostEqual(vap["pdl"], 20.80, places=2)
        self.assertAlmostEqual(vap["pdc"], 21.50, places=2)
        self.assertIsNotNone(vap["poc"])
        self.assertLessEqual(vap["val"], vap["poc"])
        self.assertLessEqual(vap["poc"], vap["vah"])
        # Heavy volume cluster around 19.90-20.50 pulls POC below 20.80
        self.assertLess(vap["poc"], 20.80)

    def test_summary_confluence_in_zone_and_llm_compaction(self):
        df = _make_df(_bullish_bos_rows())
        # Price sitting inside the bullish OB [9.85, 10.25] with VWAP and MA50 confluence
        summary = order_blocks.compute_order_block_summary(
            "UMAC",
            current_price=10.05,
            daily_df=df,
            vwap=10.10,
            ma_50=10.00,
            strike_oi_magnet=10.00,
            atr=0.30,
        )
        self.assertEqual(summary["status"], "OK")
        self.assertEqual(summary["in_zone"], "BULLISH_OB")
        sup = summary["nearest_support_ob"]
        self.assertIsNotNone(sup)
        self.assertEqual(sup["dist_pct"], 0.0)
        self.assertIn("VWAP", sup["confluence"])
        self.assertIn("MA50", sup["confluence"])
        self.assertIn("GEX_MAGNET", sup["confluence"])
        self.assertEqual(len(summary["zones"]), 1)

        # LLM compaction strips bulky `zones` array while keeping nearest OB + VAP + in_zone
        compact_tickers, _, _ = web_server._compact_data_packet_for_llm(
            [{"ticker": "UMAC", "price": 10.05, "price_validity": "VALID", "freshness": "CURRENT", "order_blocks": summary}],
            None,
            [],
        )
        ob_llm = compact_tickers[0]["order_blocks"]
        self.assertNotIn("zones", ob_llm)
        self.assertEqual(ob_llm["in_zone"], "BULLISH_OB")
        self.assertEqual(ob_llm["nearest_support_ob"]["low"], 9.85)
        self.assertIn("vap_levels", ob_llm)

        # Subagent pre-hydration also receives compacted order_blocks without bulky zones
        import json
        import agent_framework
        pre_raw = agent_framework.build_subagent_prehydration_json(
            [
                {"ticker": "UMAC", "price": 10.05, "price_validity": "VALID", "freshness": "CURRENT", "order_blocks": summary},
                {"ticker": "EMPTY", "price": 5.0, "price_validity": "VALID", "freshness": "CURRENT", "order_blocks": {"status": "UNAVAILABLE"}},
            ],
            {},
            "OPEN",
        )
        pre_parsed = json.loads(pre_raw)
        by_sym = {t["ticker"]: t for t in pre_parsed["tickers"]}
        self.assertIn("order_blocks", by_sym["UMAC"])
        self.assertNotIn("zones", by_sym["UMAC"]["order_blocks"])
        self.assertEqual(by_sym["UMAC"]["order_blocks"]["in_zone"], "BULLISH_OB")
        self.assertNotIn("order_blocks", by_sym["EMPTY"])


if __name__ == "__main__":
    unittest.main()
