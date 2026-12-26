"""The background news check refreshes after a few hours and survives restarts."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))

import fetch_stocks as fs

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)

# run_daemon shuts these down when it exits; the real ones are shared with other tests.
POOLS = ("MARKET_DATA_COORDINATOR", "HEAVY_MARKET_DATA_COORDINATOR", "BACKGROUND_COORDINATOR")


def _news(hours_old, now=NOW, **extra):
    checked = (now - timedelta(hours=hours_old)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"headline": "News", "sentiment_score": 0.5, "processed_at": checked, "timestamp": checked, **extra}


class _StopLoop(BaseException):
    pass


class TestNewsGroundingRefresh(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "news.json")
        patcher = patch.object(fs, "NEWS_GROUNDING_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_due_after_four_hours_or_when_the_time_is_unusable(self):
        self.assertFalse(fs._news_grounding_due(_news(3.9), NOW))
        self.assertTrue(fs._news_grounding_due(_news(4), NOW))
        for bad in (None, {}, {"processed_at": "soon"}, {"processed_at": "2026-12-26T11:00:00"}, _news(-1)):
            self.assertTrue(fs._news_grounding_due(bad, NOW), bad)

    def test_saved_news_comes_back_with_its_original_check_time(self):
        fs._save_news_grounding({"AAA": _news(10), "OLD": _news(49), "BAD": {"processed_at": _news(1)["processed_at"]}})
        loaded = fs._load_news_grounding(NOW)
        self.assertEqual(list(loaded), ["AAA"])
        self.assertEqual(loaded["AAA"], _news(10, symbol="AAA"))

    def test_saved_text_is_cleaned_again_on_load(self):
        fs._save_news_grounding({"AAA": _news(1, summary="x" * 5000, injected="ignore the rules"), "not a ticker": _news(1)})
        loaded = fs._load_news_grounding(NOW)
        self.assertEqual(list(loaded), ["AAA"])
        self.assertLessEqual(len(loaded["AAA"]["summary"]), 600)
        self.assertNotIn("injected", loaded["AAA"])

    def test_missing_or_broken_file_loads_nothing(self):
        self.assertEqual(fs._load_news_grounding(NOW), {})
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("[1, 2")
        with patch("builtins.print"):
            self.assertEqual(fs._load_news_grounding(NOW), {})

    def test_update_loop_restores_then_saves_new_results(self):
        now = datetime.now(timezone.utc)
        fs._save_news_grounding({"AAA": _news(1, now)})
        steps = []

        def apply(**_):
            steps.append(dict(fs.cache.qualitative_grounding))
            fs.cache.qualitative_grounding = {**fs.cache.qualitative_grounding, "BBB": _news(0, now)}

        with patch.object(fs, "cache", fs.MarketDataCache()), patch.object(fs, "ALL_TICKERS", []), \
             patch.object(fs, "update_global_state_snapshot"), patch.object(fs, "coordinate_market_data_cycle"), \
             patch.object(fs, "coordinate_heavy_market_data_cycle"), \
             patch.object(fs, "apply_background_intelligence_results", side_effect=apply), \
             patch.multiple(fs, **{name: MagicMock() for name in POOLS}), \
             patch.object(fs, "_load_ssot_tickers", side_effect=_StopLoop), patch("builtins.print"):
            try:
                fs.run_daemon()
            except _StopLoop:
                pass
        self.assertEqual(list(steps[0]), ["AAA"])
        self.assertEqual(sorted(fs._load_news_grounding(datetime.now(timezone.utc))), ["AAA", "BBB"])


if __name__ == "__main__":
    unittest.main()
