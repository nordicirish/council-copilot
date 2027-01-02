"""Waiting buys: did the price reach the stated level, and what happened next. Synthetic bars only."""

import copy
from datetime import date, timedelta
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

import decision_backtester as db
import waiting_buy_evaluator as wbe

AFTER_CLOSE = "2026-06-01T21:00:00Z"  # Monday 17:00 New York: the watch starts on Tuesday
INTRADAY = "2026-06-01T15:00:00Z"  # Monday 11:00 New York
PREMARKET = "2026-06-01T12:00:00Z"  # Monday 08:00 New York


def _dates(count, start=date(2026, 6, 1)):
    out = []
    while len(out) < count:
        if start.weekday() < 5:
            out.append(start)
        start += timedelta(days=1)
    return out


def _bars(ohlc, pad_to=0, **extra):
    """Daily bars from Monday 2026-06-01; the last close is repeated as flat bars up to `pad_to`."""
    rows = list(ohlc) + [(ohlc[-1][3],) * 4] * max(0, pad_to - len(ohlc))
    df = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close"], index=pd.to_datetime(_dates(len(rows))))
    for name, by_pos in extra.items():
        df[name.replace("_", " ")] = [by_pos.get(i, 0.0) for i in range(len(rows))]
    return df


def _row(levels, op=None, spot="120", text="", condition="CONDITIONAL", state="AWAITING_TRIGGER", **over):
    votes = {
        "price": spot, "levels": levels, "trigger_op": op, "price_condition": condition, "trigger_state": state,
        "text_truncated": False, **over.pop("votes", {}),
    }
    return {
        "id": 1, "ticker": "ACME", "action_proposed": "BUY", "decision_outcome": "RECOMMENDED",
        "timestamp_utc": AFTER_CLOSE, "session_id": "s1", "votes": votes,
        "transcript_text": text or "BUY ACME if the price gets there", **over,
    }


BREAKOUT = {"trigger": "130"}
DIP = {"trigger": "110"}
FLAT = (120, 121, 119, 120)


class WaitingBuyCase(unittest.TestCase):
    def evaluate(self, rows, bars, spy=None):
        rows = rows if isinstance(rows, list) else [rows]
        frames = {"ACME": bars, "SPY": spy}
        return wbe.evaluate_waiting_buys(rows, history_provider=lambda s: frames.get(s))

    def one(self, row, bars, spy=None):
        result = self.evaluate(row, bars, spy)
        self.assertEqual(len(result["rows"]), 1, result["summary"])
        return result["rows"][0]


class TestReachingThePrice(WaitingBuyCase):
    def test_breakout_reached_at_the_level_and_followed_against_spy(self):
        bars = _bars([FLAT, FLAT, (128, 133, 127, 132)] + [(132, 133, 131, 132)] * 4 + [(138, 139, 137, 138.6)], 30)
        spy = _bars([(500,) * 4] * 7 + [(505,) * 4], 30)
        row = self.one(_row(BREAKOUT, ">="), bars, spy)
        self.assertEqual(row["outcome"], "PRICE_REACHED")
        self.assertEqual((row["reached_at"], row["reached_price"], row["sessions_to_reach"]), ("LEVEL", 130.0, 2))
        self.assertEqual(row["resolved_date"], "2026-06-03")
        self.assertEqual(row["after_reach"]["5d"], {
            "stock_pct": 5.0, "vs_spy_pct": 4.0, "from_reached_price_pct": 6.62,
        })
        self.assertEqual(row["stop_after_reach"], "NO_STOP_STATED")

    def test_open_beyond_the_level_uses_the_open(self):
        for levels, op, bar, price in (
            (BREAKOUT, ">=", (134, 136, 133, 135), 134.0),
            (DIP, "<=", (106, 108, 105, 107), 106.0),
        ):
            with self.subTest(op=op):
                row = self.one(_row(levels, op), _bars([FLAT, bar], 30))
                self.assertEqual((row["reached_at"], row["reached_price"]), ("OPEN", price))

    def test_limit_buy_waits_for_the_limit(self):
        row = self.one(_row({"limit": "115"}, condition="LIMIT"), _bars([FLAT, (118, 119, 115, 117)], 30))
        self.assertEqual((row["outcome"], row["reached_price"]), ("PRICE_REACHED", 115.0))
        row = self.one(_row({"limit": "115"}, condition="LIMIT"), _bars([FLAT, (118, 119, 115.5, 117)], 30))
        self.assertEqual(row["outcome"], "NOT_REACHED")

    def test_breakout_gapping_above_its_cap_is_reached_only_if_price_comes_back(self):
        capped = {"trigger": "130", "max_price": "134"}
        gap = (138, 140, 136, 139)
        self.assertEqual(self.one(_row(capped, ">="), _bars([FLAT, gap], 30))["outcome"], "NOT_REACHED")
        row = self.one(_row(capped, ">="), _bars([FLAT, gap, (138, 139, 133, 134)], 30))
        self.assertEqual((row["outcome"], row["reached_price"], row["sessions_to_reach"]), ("PRICE_REACHED", 134.0, 2))

    def test_watch_window_is_twenty_sessions(self):
        hit = (128, 131, 127, 130)
        self.assertEqual(self.one(_row(BREAKOUT, ">="), _bars([FLAT] * 20 + [hit], 45))["sessions_to_reach"], 20)
        self.assertEqual(self.one(_row(BREAKOUT, ">="), _bars([FLAT] * 21 + [hit], 45))["outcome"], "NOT_REACHED")
        self.assertEqual(self.one(_row(BREAKOUT, ">="), _bars([FLAT] * 20))["outcome"], "STILL_WATCHING")
        self.assertEqual(self.one(_row(BREAKOUT, ">="), _bars([FLAT] * 21))["outcome"], "NOT_REACHED")

    def test_close_condition_ignores_a_move_that_does_not_hold(self):
        bars = _bars([FLAT, (128, 135, 127, 129), (129, 134, 128, 133)], 30)
        row = self.one(_row(BREAKOUT, ">=", text="BUY ACME if it closes above $130"), bars)
        self.assertEqual((row["resolved_date"], row["reached_at"], row["reached_price"]), ("2026-06-03", "CLOSE", 133.0))
        self.assertTrue(row["needs_close"])
        # The same bars without a close condition are reached a day earlier.
        self.assertEqual(self.one(_row(BREAKOUT, ">="), bars)["resolved_date"], "2026-06-02")

    def test_close_phrase_in_the_other_direction_belongs_to_the_stop(self):
        row = _row({"trigger": "130", "stop": "118"}, ">=", text="BUY ACME above $130, exit on a close below $118")
        result = self.one(row, _bars([FLAT, (128, 131, 127, 129)], 30))
        self.assertEqual((result["outcome"], result["needs_close"]), ("PRICE_REACHED", False))


class TestDecisionDay(WaitingBuyCase):
    def test_day_range_alone_cannot_say_whether_the_move_came_after_the_call(self):
        row = self.one(_row(BREAKOUT, ">=", timestamp_utc=INTRADAY), _bars([(120, 131, 119, 125), FLAT], 30))
        self.assertEqual(row["outcome"], "DECISION_DAY_UNCLEAR")

    def test_close_beyond_the_level_proves_it_was_crossed_after_the_call(self):
        row = self.one(_row(BREAKOUT, ">=", timestamp_utc=INTRADAY), _bars([(120, 133, 119, 132)], 30))
        self.assertEqual((row["outcome"], row["sessions_to_reach"], row["reached_price"]), ("PRICE_REACHED", 0, 130.0))
        row = self.one(_row(DIP, "<=", timestamp_utc=INTRADAY), _bars([(120, 121, 107, 108)], 30))
        self.assertEqual((row["outcome"], row["reached_price"]), ("PRICE_REACHED", 110.0))

    def test_untouched_day_moves_on_to_the_next_session(self):
        row = self.one(_row(BREAKOUT, ">=", timestamp_utc=INTRADAY), _bars([FLAT, (128, 131, 127, 130)], 30))
        self.assertEqual((row["resolved_date"], row["sessions_to_reach"]), ("2026-06-02", 1))

    def test_premarket_and_after_close_calls(self):
        bars = _bars([(126, 131, 119, 125), FLAT], 30)
        self.assertEqual(self.one(_row(BREAKOUT, ">=", timestamp_utc=PREMARKET), bars)["resolved_date"], "2026-06-01")
        self.assertEqual(self.one(_row(BREAKOUT, ">="), bars)["outcome"], "NOT_REACHED")

    def test_weekend_call_starts_on_monday(self):
        row = self.one(_row(BREAKOUT, ">=", timestamp_utc="2026-06-06T15:00:00Z"),
                       _bars([FLAT] * 5 + [(128, 131, 127, 130)], 40))
        self.assertEqual((row["resolved_date"], row["sessions_to_reach"]), ("2026-06-08", 1))

    def test_close_condition_counts_the_decision_day_close_only_for_calls_before_it(self):
        bars = _bars([(120, 133, 119, 132), FLAT], 30)
        text = "BUY ACME on a close above $130"
        self.assertEqual(self.one(_row(BREAKOUT, ">=", text=text, timestamp_utc=INTRADAY), bars)["outcome"], "PRICE_REACHED")
        self.assertEqual(self.one(_row(BREAKOUT, ">=", text=text), bars)["outcome"], "NOT_REACHED")


class TestStops(WaitingBuyCase):
    def test_dip_reaches_its_level_before_its_stop_unless_it_opens_below_it(self):
        levels = {"trigger": "110", "stop": "105"}
        row = self.one(_row(levels, "<="), _bars([FLAT, (115, 116, 104, 106)], 45))
        self.assertEqual((row["outcome"], row["stop_after_reach"]), ("PRICE_REACHED", "YES"))
        row = self.one(_row(levels, "<="), _bars([FLAT, (103, 111, 102, 109)], 45))
        self.assertEqual(row["outcome"], "STOP_BEFORE_ENTRY")

    def test_breakout_stop_order_inside_one_bar_is_unknown(self):
        levels = {"trigger": "130", "stop": "118"}
        row = self.one(_row(levels, ">="), _bars([FLAT, (121, 131, 117, 130)], 45))
        self.assertEqual((row["outcome"], row["stop_after_reach"]), ("PRICE_REACHED", "UNCLEAR"))

    def test_breakout_stop_crossed_earlier_is_only_noted(self):
        levels = {"trigger": "130", "stop": "118"}
        row = self.one(_row(levels, ">="), _bars([FLAT, (119, 120, 116, 119), (128, 131, 127, 130)], 45))
        self.assertEqual((row["outcome"], row["stop_after_reach"]), ("PRICE_REACHED", "NO"))
        self.assertTrue(row["stop_level_crossed_before_reach"])

    def test_stop_hit_later_and_not_hit_yet(self):
        levels = {"trigger": "130", "stop": "118"}
        touch = (128, 131, 127, 130)
        self.assertEqual(self.one(_row(levels, ">="), _bars([FLAT, touch, (119, 120, 117, 118)], 30))["stop_after_reach"], "YES")
        self.assertEqual(self.one(_row(levels, ">="), _bars([FLAT, touch], 5))["stop_after_reach"], "NOT_YET")

    def test_close_trigger_breakout_stop_crossed_before_close_is_stop_before_entry(self):
        levels = {"trigger": "130", "stop": "118"}
        text = "BUY ACME if it closes above $130, stop $118"
        bar = (121, 132, 117, 131)

        after_close = self.one(_row(levels, ">=", text=text), _bars([FLAT, bar], 45))
        self.assertEqual((after_close["outcome"], after_close["resolved_date"]), ("STOP_BEFORE_ENTRY", "2026-06-02"))
        self.assertNotIn("after_reach", after_close)
        self.assertNotIn("stop_after_reach", after_close)

        premarket = self.one(_row(levels, ">=", text=text, timestamp_utc=PREMARKET), _bars([bar, FLAT], 45))
        self.assertEqual((premarket["outcome"], premarket["resolved_date"]), ("STOP_BEFORE_ENTRY", "2026-06-01"))

        intraday = self.one(_row(levels, ">=", text=text, timestamp_utc=INTRADAY), _bars([bar, FLAT], 45))
        self.assertEqual((intraday["outcome"], intraday["stop_after_reach"]), ("PRICE_REACHED", "NO"))

    def test_close_trigger_breakout_without_stop_breach_reaches_price(self):
        levels = {"trigger": "130", "stop": "118"}
        text = "BUY ACME if it closes above $130, stop $118"
        row = self.one(_row(levels, ">=", text=text), _bars([FLAT, (121, 132, 119, 131)], 45))
        self.assertEqual((row["outcome"], row["reached_at"], row["reached_price"]), ("PRICE_REACHED", "CLOSE", 131.0))
        self.assertEqual(row["stop_after_reach"], "NO")
        self.assertFalse(row["stop_level_crossed_before_reach"])

    def test_intraday_breakout_same_bar_remains_unclear_unlike_close_trigger(self):
        levels = {"trigger": "130", "stop": "118"}
        row = self.one(_row(levels, ">="), _bars([FLAT, (121, 132, 117, 131)], 45))
        self.assertEqual((row["outcome"], row["stop_after_reach"]), ("PRICE_REACHED", "UNCLEAR"))

    def test_close_trigger_dip_stop_ordering_preserved(self):
        levels = {"trigger": "110", "stop": "105"}
        text = "BUY ACME if it closes below $110, stop $105"
        breached = self.one(_row(levels, "<=", text=text), _bars([FLAT, (115, 116, 104, 108)], 45))
        self.assertEqual((breached["outcome"], breached["resolved_date"]), ("STOP_BEFORE_ENTRY", "2026-06-02"))
        clean = self.one(_row(levels, "<=", text=text), _bars([FLAT, (115, 116, 106, 108)], 45))
        self.assertEqual((clean["outcome"], clean["reached_at"], clean["reached_price"]), ("PRICE_REACHED", "CLOSE", 108.0))
        self.assertEqual(clean["stop_after_reach"], "NO")


class TestPriceBasis(WaitingBuyCase):
    def test_exact_touch_survives_a_later_dividend(self):
        # Raw low is exactly $110 on the second bar; a $1.20 dividend on the fourth bar scales earlier bars by 0.99.
        f = 118.8 / (118.8 + 1.2)
        raw = [FLAT, (115, 116, 110, 112), FLAT]
        adjusted = [tuple(x * f for x in b) for b in raw] + [(118.8,) * 4]
        row = self.one(_row(DIP, "<="), _bars(adjusted, 30, Dividends={3: 1.2}))
        self.assertEqual((row["outcome"], row["reached_price"]), ("PRICE_REACHED", 110.0))
        higher = [adjusted[0], tuple(x * f for x in (115, 116, 110.2, 112))] + adjusted[2:]
        self.assertEqual(self.one(_row(DIP, "<="), _bars(higher, 30, Dividends={3: 1.2}))["outcome"], "NOT_REACHED")

    def test_dividend_before_the_touch_does_not_move_the_level(self):
        f = 118.8 / (118.8 + 1.2)
        bars = [tuple(x * f for x in FLAT), (118.8,) * 4, (112, 113, 110, 111)]
        row = self.one(_row(DIP, "<="), _bars(bars, 30, Dividends={1: 1.2}))
        self.assertEqual((row["outcome"], row["reached_price"]), ("PRICE_REACHED", 110.0))

    def test_split_after_the_call_moves_the_level(self):
        # 2:1 split on the third bar: the $130 level is $65 on every adjusted bar.
        half = tuple(x / 2 for x in FLAT)
        hit = _bars([half, half, half, (64, 66, 63, 65)], 30, Stock_Splits={2: 2.0})
        self.assertEqual(self.one(_row(BREAKOUT, ">="), hit)["resolved_date"], "2026-06-04")
        self.assertEqual(self.one(_row(BREAKOUT, ">="), _bars([half], 30, Stock_Splits={2: 2.0}))["outcome"], "NOT_REACHED")

    def test_unexplained_price_basis_is_not_checked(self):
        row = self.one(_row(BREAKOUT, ">="), _bars([(12, 12.1, 11.9, 12)], 30))
        self.assertEqual((row["outcome"], row["reason"]), ("NOT_CHECKABLE", "PRICE_BASIS_UNCLEAR"))

    def test_separate_adjusted_close_column(self):
        bars = _bars([FLAT, (115, 116, 110, 112)], 30)
        bars["Adj Close"] = bars["Close"] * 0.98
        self.assertEqual(self.one(_row(DIP, "<="), bars)["outcome"], "PRICE_REACHED")
        bars["Stock Splits"] = [0.0, 0.0, 2.0] + [0.0] * (len(bars) - 3)
        self.assertEqual(self.one(_row(DIP, "<="), bars)["reason"], "PRICE_BASIS_UNCLEAR")

    def test_missing_bars_are_never_read_as_not_reached(self):
        self.assertEqual(self.one(_row(BREAKOUT, ">="), None)["outcome"], "NO_PRICE_HISTORY")
        old = _row(BREAKOUT, ">=", timestamp_utc="2026-05-01T21:00:00Z")
        self.assertEqual(self.one(old, _bars([FLAT], 30))["outcome"], "NO_PRICE_HISTORY")
        close_only = _bars([FLAT], 30)[["Close"]]
        self.assertEqual(self.one(_row(BREAKOUT, ">="), close_only)["reason"], "BARS_INCOMPLETE")


class TestWhatIsNotChecked(WaitingBuyCase):
    def test_reasons(self):
        cases = [
            ("already met", _row(DIP, "<=", state="CONDITION_MET"), "ALREADY_MET", None),
            ("invalidated", _row(DIP, "<=", state="INVALIDATED"), "INVALIDATED_AT_CALL", None),
            ("unclear terms", _row({}, condition="UNCLEAR", state="NOT_EVALUABLE"), "NOT_CHECKABLE", "TERMS_UNCLEAR"),
            ("no live quote", _row(DIP, "<=", state="DATA_NOT_LIVE", spot=None), "NOT_CHECKABLE", "NO_QUOTE_AT_CALL"),
            ("no price of its own", _row({}, state="NOT_EVALUABLE"), "NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"),
            ("only a limit", _row({"limit": "115"}), "NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"),
            ("no comparator", _row(BREAKOUT), "NOT_CHECKABLE", "TERMS_UNREADABLE"),
            ("bad level", _row({"trigger": "abc"}, ">="), "NOT_CHECKABLE", "TERMS_UNREADABLE"),
            ("cut-off text", _row(BREAKOUT, ">=", votes={"text_truncated": True}), "NOT_CHECKABLE", "TEXT_INCOMPLETE"),
            ("volume", _row(BREAKOUT, ">=", text="BUY ACME above $130 on RVOL > 1.5"), "NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"),
            ("close above VWAP", _row(BREAKOUT, ">=", text="BUY ACME above $130, close above VWAP"),
             "NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"),
            ("empty range", _row({"trigger": "130", "limit": "125"}, ">="), "NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"),
        ]
        for name, row, outcome, reason in cases:
            with self.subTest(name):
                got = self.one(row, _bars([FLAT, (128, 140, 90, 130)], 30))
                self.assertEqual((got["outcome"], got["reason"]), (outcome, reason))
                self.assertNotIn("after_reach", got)

    def test_rows_that_are_not_waiting_buys_are_left_out(self):
        waiting = _row(BREAKOUT, ">=")
        rows = [
            {**copy.deepcopy(waiting), "id": 2, "session_id": "a", "decision_outcome": "ALERT_FIRED"},
            {**copy.deepcopy(waiting), "id": 3, "session_id": "b", "action_proposed": "WATCH"},
            {**copy.deepcopy(waiting), "id": 4, "session_id": "c", "action_proposed": "TRIM"},
            _row({}, condition="UNCONDITIONAL", state="NO_CONDITION", id=5, session_id="d"),
            {"id": 6, "ticker": "ACME", "action_proposed": "BUY", "decision_outcome": "RECOMMENDED",
             "timestamp_utc": AFTER_CLOSE, "votes": {"price": 120}},
            {**copy.deepcopy(waiting), "id": 7, "session_id": "e"},
            {**copy.deepcopy(waiting), "id": 8, "session_id": "e", "action_proposed": "SELL"},
            "not a row",
        ]
        self.assertEqual(self.evaluate(rows, _bars([FLAT], 30))["rows"], [])
        self.assertEqual(self.evaluate("not a log", None)["summary"]["waiting_buys"], 0)

    def test_waiting_buy_held_beside_another_call_is_counted_not_checked(self):
        other = {"action": "BUY", "price_condition": "CONDITIONAL", "trigger_state": "AWAITING_TRIGGER"}
        hold = _row({}, action_proposed="HOLD", votes={"other_actions": [other, "junk", {"action": "HOLD"}]})
        result = self.evaluate(hold, _bars([FLAT], 30))
        self.assertEqual((result["summary"]["held_beside_another_call"], result["rows"]), (1, []))


class TestSummary(WaitingBuyCase):
    def test_repeats_collapse_until_the_first_is_resolved(self):
        bars = _bars([FLAT, FLAT, (128, 131, 127, 130)] + [FLAT] * 3, 45)
        rows = [
            _row(BREAKOUT, ">=", id=i, session_id=f"s{i}", timestamp_utc=f"2026-06-0{day}T21:00:00Z")
            for i, day in ((1, 1), (2, 2), (3, 4))
        ]
        result = self.evaluate(rows, bars)
        self.assertEqual(result["summary"]["repeats_left_out"], 1)
        self.assertEqual([r["id"] for r in result["rows"]], [3, 1])  # newest first
        other_level = _row({"trigger": "131"}, ">=", id=4, session_id="s4")
        self.assertEqual(self.evaluate(rows[:1] + [other_level], bars)["summary"]["repeats_left_out"], 0)

    def _many(self, count, reached):
        frames = {f"T{i:02d}": _bars([FLAT, (128, 131, 127, 130)] if i < reached else [FLAT], 45) for i in range(count)}
        frames["SPY"] = _bars([(500,) * 4], 45)
        rows = [_row(BREAKOUT, ">=", id=i, ticker=f"T{i:02d}", session_id=f"s{i}") for i in range(count)]
        return wbe.evaluate_waiting_buys(rows, history_provider=frames.get)["summary"]

    def test_rates_need_twenty_finished_calls(self):
        few = self._many(19, 10)
        self.assertTrue(few["sample_is_small"])
        self.assertIsNone(few["reach_rate_pct"])
        self.assertEqual((few["finished_count"], few["finished_reached_count"]), (19, 10))
        enough = self._many(40, 20)
        self.assertEqual((enough["reach_rate_pct"], enough["finished_reached_within_5_sessions"]), (50.0, 20))
        self.assertEqual(enough["median_vs_spy_20d_after_reach_pct"], 0.0)
        self.assertEqual(enough["median_20d_since_call_reached_pct"], 8.33)
        self.assertEqual(enough["median_20d_since_call_not_reached_pct"], 0.0)

    def test_an_early_touch_waits_for_its_full_window_before_it_counts(self):
        summary = self.evaluate(_row(BREAKOUT, ">="), _bars([FLAT, (128, 131, 127, 130)], 10))["summary"]
        self.assertEqual((summary["by_outcome"]["PRICE_REACHED"], summary["finished_count"]), (1, 0))

    def test_limit_applies_to_rows_not_to_the_summary(self):
        rows = [_row(DIP, "<=", id=i, session_id=f"s{i}", state="CONDITION_MET") for i in range(5)]
        for limit, shown in ((2, 2), (0, 5), (-4, 1), (9999, 5)):
            result = wbe.evaluate_waiting_buys(rows, history_provider=lambda s: None, limit=limit)
            self.assertEqual((len(result["rows"]), result["summary"]["waiting_buys"]), (shown, 5))


class TestReviewRemediation(WaitingBuyCase):
    def test_close_at_another_price_is_not_checkable(self):
        bars = _bars([FLAT, (128, 140, 90, 130)], 30)
        for text in ("BUY ACME above $130 if SPY closes above $550", "BUY ACME above $130 if it closes above $135",
                     "BUY ACME above $130, exit on a close below $100"):
            with self.subTest(text):
                row = self.one(_row({"trigger": "130", "stop": "118"}, ">=", text=text), bars)
                self.assertEqual((row["outcome"], row["reason"]), ("NOT_CHECKABLE", "NEEDS_MORE_THAN_PRICE"))

    def test_unreadable_timestamp_does_not_hide_a_later_call(self):
        rows = [_row(BREAKOUT, ">=", id=1, session_id="a", timestamp_utc="not a time"),
                _row(BREAKOUT, ">=", id=2, session_id="b")]
        result = self.evaluate(rows, _bars([FLAT, (128, 131, 127, 130)], 45))
        self.assertEqual(result["summary"]["repeats_left_out"], 0)
        self.assertIn((2, "PRICE_REACHED"), [(r["id"], r["outcome"]) for r in result["rows"]])

    def test_decision_day_close_below_the_stop_counts_for_a_close_dip(self):
        row = _row({"trigger": "110", "stop": "105"}, "<=", text="BUY ACME if it closes below $110, stop $105",
                   timestamp_utc=INTRADAY)
        self.assertEqual(self.one(row, _bars([(115, 116, 103, 104)], 30))["outcome"], "STOP_BEFORE_ENTRY")
        # A decision-day low below the stop may predate the call, so only a close below it counts.
        self.assertEqual(self.one(row, _bars([(115, 116, 103, 108)], 30))["outcome"], "PRICE_REACHED")

    def test_only_price_level_keys_are_returned(self):
        row = self.one(_row({"trigger": "130", "note": "x"}, ">="), _bars([FLAT, (128, 131, 127, 130)], 30))
        self.assertEqual(row["levels"], {"trigger": "130"})


class TestReadOnly(WaitingBuyCase):
    def test_log_is_untouched_and_nothing_enters_the_backtest(self):
        log = [_row(BREAKOUT, ">=")]
        before = copy.deepcopy(log)
        bars = _bars([FLAT, (128, 131, 127, 130)], 45)
        result = self.evaluate(log, bars, _bars([(500,) * 4], 45))
        self.assertEqual(log, before)
        self.assertEqual(result["rows"][0]["outcome"], "PRICE_REACHED")
        self.assertEqual(db.scored_decisions(log)[0], [])

    def test_only_saved_prices_are_used(self):
        from fetch_stocks import cache

        frames = {"ACME": _bars([FLAT, (128, 131, 127, 130)], 45), "SPY": _bars([(500,) * 4], 45)}
        with patch("yfinance.Ticker", side_effect=AssertionError("must not download")):
            with patch.object(cache, "history", frames):
                self.assertEqual(wbe.evaluate_waiting_buys([_row(BREAKOUT, ">=")])["rows"][0]["outcome"], "PRICE_REACHED")
            with patch.object(cache, "history", {}):
                result = wbe.evaluate_waiting_buys([_row(BREAKOUT, ">=")])
        self.assertEqual(result["rows"][0]["outcome"], "NO_PRICE_HISTORY")
        self.assertIsNone(result["prices_through"])

    def test_endpoint(self):
        from fastapi.testclient import TestClient
        import web_server

        class _Store:
            def get_decision_log(self):
                return [_row(DIP, "<=", state="CONDITION_MET")]

        client = TestClient(web_server.app)
        with patch.object(web_server, "get_persistence_service", return_value=_Store()):
            ok = client.get("/api/analytics/waiting_buys?limit=5")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["rows"][0]["outcome"], "ALREADY_MET")
        with patch.object(web_server, "get_persistence_service", side_effect=RuntimeError("store down")):
            failed = client.get("/api/analytics/waiting_buys")
        self.assertEqual(failed.status_code, 503)
        self.assertNotIn("store down", failed.text)


if __name__ == "__main__":
    unittest.main()
