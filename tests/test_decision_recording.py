"""Decision-recording integrity: what a Council reply or a fired alert is stored as, and what gets scored.

Synthetic data only. No network, no real context/ files; every store lives in a temporary directory.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))
sys.path.insert(1, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import backfill_decision_log  # noqa: E402
import decision_backtester as db  # noqa: E402
import fetch_stocks  # noqa: E402
import sell_signal_evaluator  # noqa: E402
import web_server  # noqa: E402
from alert_monitor import AlertMonitor  # noqa: E402
from colab_calibration import export_colab_bundle  # noqa: E402
from council_context import recent_decisions  # noqa: E402
from tool_registry import execution_role_context  # noqa: E402
from persistence import (  # noqa: E402
    JsonPersistenceAdapter,
    PersistenceService,
    SqlitePersistenceAdapter,
)
from python.database.manager import DatabaseManager, PRIMARY_FINANCIAL_PROFILE  # noqa: E402
from python.database.schema import SchemaMigrator  # noqa: E402
from tests.test_web_chat_endpoint import _IsolatedChatTestMixin  # noqa: E402

KNOWN = {"UMAC", "NVDA", "AMD", "GOOG", "RCAT", "AKAM"}
HEADING = "### 🎯 Actionable Recommendations\n"
# A weekday at 12:00 New York, well outside the opening noise window.
NOON_TS = pd.Timestamp("2026-10-07 12:00", tz="America/New_York").timestamp()


def extract(*bullets, known=KNOWN):
    unscored, conflicts = [], []
    scored = db.extract_chat_recommendations(
        HEADING + "\n".join(bullets), known, conflicts_out=conflicts, unscored_out=unscored
    )
    return scored, unscored, conflicts


def one(bullet):
    """The single item a one-bullet reply produces, scorable or not."""
    scored, unscored, _ = extract(bullet)
    items = scored + unscored
    if len(items) != 1:
        raise AssertionError(f"{bullet!r} produced {len(items)} items: {items}")
    return items[0]


def snapshot(prices, freshness="CURRENT"):
    return {"status": "OPEN", "tickers": [
        {"ticker": t, "price": p, "price_validity": "VALID", "freshness": freshness,
         "observation_time": "2026-10-07T15:59:00+00:00"}
        for t, p in prices.items()
    ]}


PRICES = {"UMAC": 9.00, "NVDA": 120.0, "AMD": 150.0, "GOOG": 275.0, "RCAT": 11.0, "AKAM": 91.0, "SPY": 500.0}


def log_reply(service, *bullets, **kwargs):
    stats = {}
    kwargs.setdefault("live_state", snapshot(PRICES))
    with patch.object(web_server, "get_persistence_service", return_value=service), \
            patch.object(web_server.framework, "log"):
        count = web_server._log_chat_recommendations(
            HEADING + "\n".join(bullets), kwargs.pop("turn_id", "turn-1"), KNOWN, capture_stats=stats, **kwargs
        )
    return count, stats


def rows_of(service):
    return [c.args[0] for c in service.append_decision_log.call_args_list]


def stored(ticker, day, action, outcome="RECOMMENDED", votes=None, session=None, hour=15):
    return {
        "session_id": session or f"{ticker}-{day}-{action}-{hour}", "ticker": ticker, "action_proposed": action,
        "decision_outcome": outcome,
        "votes": {"source": "chat_recommendation"} if votes is None else votes,
        "transcript_text": f"[{action}] {ticker}", "timestamp": f"{day}T{hour:02d}:00:00+00:00",
    }


def _frame(base, step):
    index = pd.bdate_range("2026-10-05", periods=40, tz="America/New_York")
    close = [round(base + step * i + (0.3 if i % 3 == 0 else -0.2), 4) for i in range(len(index))]
    return pd.DataFrame({"Open": close, "High": [c + 0.5 for c in close],
                         "Low": [c - 0.5 for c in close], "Close": close}, index=index)


HIST = {"SPY": _frame(500, 0.5), "UMAC": _frame(10, 0.05), "RCAT": _frame(12, -0.08),
        "AKAM": _frame(90, 0.2), "NVDA": _frame(120, -0.4), "AMD": _frame(140, 0.6), "GOOG": _frame(280, -0.3)}


class TestActionsAndWording(unittest.TestCase):
    def test_all_eleven_actions(self):
        cases = [
            ("BUY", "BUY", None, "BUY_SIDE"), ("ADD", "ADD", None, "BUY_SIDE"),
            ("ACCUMULATE", "ACCUMULATE", None, "BUY_SIDE"), ("HOLD", "HOLD", None, "NEUTRAL"),
            ("TRIM", "TRIM", None, "SELL_SIDE"), ("SELL", "SELL", None, "SELL_SIDE"),
            ("EXIT", "EXIT", None, "SELL_SIDE"), ("REDUCE", "REDUCE", None, "SELL_SIDE"),
            ("AVOID", "AVOID", None, "INFORMATIONAL"), ("WATCH", "WATCH", "WATCH", "INFORMATIONAL"),
            ("EXECUTE", "UNRESOLVED", "UNRESOLVED", None),
        ]
        for word, action, record_class, action_class in cases:
            with self.subTest(word=word):
                scored, unscored, _ = extract(f"- **[{word}] NVDA** — note")
                items = unscored if record_class else scored
                self.assertEqual(len(scored) + len(unscored), 1)
                self.assertEqual(items[0]["action"], action)
                self.assertEqual(items[0].get("record_class"), record_class)
                if action_class:
                    self.assertEqual(db.recommendation_class(action), action_class)
        self.assertEqual(db.recommendation_class("EXECUTE"), "VERDICT")
        self.assertEqual(one("- [EXECUTE] NVDA — buy 5 sh")["unresolved_reason"], "VERDICT_WITHOUT_DIRECTION")

    def test_positive_negated_waiting_and_ambiguous_wording(self):
        cases = [
            ("- [BUY NOW] NVDA — at market", "BUY", None),
            ("- BUY NOW NVDA", "BUY", None),
            ("- [BUY ON TRIGGER] NVDA — if above $125", "BUY", None),
            ("- BUY ON TRIGGER NVDA — if above $125", "BUY", None),
            ("- [BUY ONLY IF] NVDA — it reclaims $125", "BUY", None),
            ("- [DO NOT BUY] NVDA — extended", "AVOID", "NEGATED_BUY"),
            ("- DON'T BUY NVDA", "AVOID", "NEGATED_BUY"),
            ("- [NOT A BUY] NVDA", "AVOID", "NEGATED_BUY"),
            ("- [AVOID BUYING] NVDA", "AVOID", "NEGATED_BUY"),
            ("- [WAIT FOR CONFIRMATION] NVDA", "WATCH", "WATCH"),
            ("- [WATCH FOR A BUY SETUP] NVDA", "WATCH", "WATCH"),
            ("- [WAIT] NVDA", "WATCH", "WATCH"),
            ("- [TRIM | SELL] NVDA — decide later", "UNRESOLVED", "UNRESOLVED"),
            ("- [HOLD/TRIM] NVDA", "UNRESOLVED", "UNRESOLVED"),
            ("- [BUY] NVDA — but do not buy this", "UNRESOLVED", "UNRESOLVED"),
            ("- [ADD] NVDA — Setup invalidated; do not buy.", "UNRESOLVED", "UNRESOLVED"),
        ]
        for bullet, action, record_class in cases:
            with self.subTest(bullet=bullet):
                item = one(bullet)
                self.assertEqual(item["ticker"], "NVDA")
                self.assertEqual(item["action"], action)
                self.assertEqual(item.get("record_class"), record_class)

    def test_prose_untracked_and_lessons_create_nothing(self):
        for bullet in (
            "- Buy the dip is not advised", "- HOLD CASH until Friday", "- ADD MORE later",
            "- BUY ZZZZ at market", "- [LESSON] NVDA — never chase", "- **[LESSON]** do not buy peaks",
            "- [TRIGGER] NVDA above $125", "Buy NVDA now, says the headline.", "- NVDA: BUY side flow is heavy",
        ):
            with self.subTest(bullet=bullet):
                self.assertEqual(extract(bullet), ([], [], []))

    def test_untracked_bracketed_is_unresolved(self):
        item = one("- [BUY] ZZZZ — at market")
        self.assertEqual((item["ticker"], item["record_class"], item["unresolved_reason"]),
                         ("ZZZZ", "UNRESOLVED", "UNTRACKED_TICKER"))

    def test_headings_section_ends_and_legacy_bullets(self):
        for end in ("## Next", "---", "<details>"):
            with self.subTest(end=end):
                scored, unscored, _ = extract("- BUY NVDA at $120", "- TRIM UMAC", end, "- SELL AMD")
                self.assertEqual([(r["ticker"], r["action"]) for r in scored], [("NVDA", "BUY"), ("UMAC", "TRIM")])
                self.assertEqual(unscored, [])
        for text in ("- [BUY] NVDA", "### AI Overview\n- [BUY] NVDA"):
            with self.subTest(text=text):
                self.assertEqual(db.extract_chat_recommendations(text, KNOWN), [])

    def test_several_tickers_and_duplicates(self):
        scored, _, _ = extract("1. [BUY] NVDA", "2. [TRIM] UMAC", "3. [HOLD] AMD", "- [BUY] NVDA")
        self.assertEqual([(r["ticker"], r["action"]) for r in scored],
                         [("NVDA", "BUY"), ("UMAC", "TRIM"), ("AMD", "HOLD")])
        scored, unscored, _ = extract("- [ADD] NVDA, AMD — split the order")
        self.assertEqual([r["ticker"] for r in scored], ["NVDA"])
        self.assertEqual([(u["ticker"], u["record_class"]) for u in unscored], [("AMD", "UNRESOLVED")])

    def test_unscored_items_are_capped_at_ten_and_scored_calls_survive(self):
        names = [f"T{chr(65 + i)}" for i in range(15)]
        scored, unscored, _ = extract(*[f"- [WATCH] {n}" for n in names], "- [BUY] NVDA",
                                      known=KNOWN | set(names))
        self.assertEqual([u["ticker"] for u in unscored], names[:10])
        self.assertEqual([r["ticker"] for r in scored], ["NVDA"])

    def test_contradictions(self):
        cases = [
            (("- [BUY] NVDA", "- [DO NOT BUY] NVDA"), True),
            (("- [HOLD] NVDA", "- [DO NOT BUY] NVDA"), False),
            (("- [HOLD] NVDA", "- [TRIM] NVDA"), True),
            (("- [ACCUMULATE] NVDA", "- [TRIM] NVDA"), True),
            (("- [HOLD] NVDA", "- [BUY] NVDA"), False),
            (("- [BUY] NVDA", "- [SELL] NVDA"), True),
            # A plainly worded ADD beside a TRIM was an A-1 conflict before this change and still is.
            (("- [TRIM] NVDA — sell 25% now", "- [ADD] NVDA — If <= $100, add 5 sh"), True),
        ]
        for bullets, conflicted in cases:
            with self.subTest(bullets=bullets):
                scored, unscored, conflicts = extract(*bullets)
                self.assertEqual([c["ticker"] for c in conflicts], ["NVDA"] if conflicted else [])
                if conflicted:
                    self.assertEqual((scored, unscored), ([], []))

    def test_buy_on_trigger_beside_defensive_call_keeps_the_defensive_call(self):
        scored, unscored, conflicts = extract("- [TRIM] NVDA — sell 25% now", "- [BUY ON TRIGGER] NVDA — if below $100")
        self.assertEqual(conflicts, [])
        self.assertEqual([r["action"] for r in scored], ["TRIM"])
        self.assertEqual([u["record_class"] for u in unscored], ["WAITING_BUY"])


class TestPriceTerms(unittest.TestCase):
    def check(self, bullet, condition, levels, spot=None, state=None):
        item = one(bullet)
        self.assertEqual(item.get("price_condition"), condition, item)
        self.assertEqual(item["levels"], levels, item)
        if state is not None:
            self.assertEqual(db.evaluate_price_condition(item, spot), state, item)

    def test_prescribed_format_bullets(self):
        cases = [
            ("- **[TRIM] UMAC** — If <= $8.75, sell 590 sh (25%) limit ~$8.73 (~$5,151; leaves 1,770 sh) — short gamma",
             "CONDITIONAL", {"trigger": "8.75", "limit": "8.73"}, 9.00, "AWAITING_TRIGGER"),
            ("- **[ADD] NVDA** — limit $120.50, buy 10 sh (2%), stop $112", "LIMIT",
             {"limit": "120.50", "stop": "112"}, 120.0, "CONDITION_MET"),
            ("- **[ADD] NVDA** — If >= $130, buy 5 sh limit ~$130.20 (~$651)", "CONDITIONAL",
             {"trigger": "130", "limit": "130.20"}, 130.1, "CONDITION_MET"),
            ("- **[ADD] NVDA** — If <= $1,234.5000, buy 1 sh", "CONDITIONAL", {"trigger": "1234.5000"},
             1300, "AWAITING_TRIGGER"),
            ("- **[ADD] UMAC** — buy 100 sh (5%) at market (~$900)", "UNCONDITIONAL", {}, 9.0, "NO_CONDITION"),
            ("- **[ADD] UMAC** — 100 sh @ $9.00 limit; do not chase above $9.25", "LIMIT",
             {"limit": "9.00", "max_price": "9.25"}, 9.1, "AWAITING_TRIGGER"),
            ("- **[ADD] NVDA** — buy 5 sh now; stop $100; target $150", "UNCONDITIONAL",
             {"stop": "100", "target": "150"}, 120, "NO_CONDITION"),
            ("- **[ADD] NVDA** — If price closes above $130, add 5 sh", "CONDITIONAL", {"trigger": "130"},
             131, "NOT_EVALUABLE"),
            ("- **[BUY ON TRIGGER] NVDA** — 5 sh", "CONDITIONAL", {}, 120, "NOT_EVALUABLE"),
            ("- **[BUY ON TRIGGER] NVDA** — $125", "CONDITIONAL", {}, 120, "NOT_EVALUABLE"),
            ("- **[ADD] NVDA** — do not add until price reclaims $125", "CONDITIONAL", {"trigger": "125"},
             120, "AWAITING_TRIGGER"),
            ("- **[ADD] NVDA** — wait for a close above $125", "CONDITIONAL", {"trigger": "125"}, None,
             "DATA_NOT_LIVE"),
            ("- **[BUY] NVDA** — 5 sh near $118", "LIMIT", {"limit": "118"}, 117, "CONDITION_MET"),
            ("- **[BUY] NVDA** — 5 sh, $118", "UNCLEAR", {}, 117, "NOT_EVALUABLE"),
            ("- **[SELL] AMD** — stop-loss $140, sell all 10 sh", "CONDITIONAL", {"trigger": "140"}, 139,
             "CONDITION_MET"),
            ("- **[TRIM] AMD** — 25% at limit $160", "LIMIT", {"limit": "160"},
             150, "AWAITING_TRIGGER"),
        ]
        for bullet, condition, levels, spot, state in cases:
            with self.subTest(bullet=bullet):
                self.check(bullet, condition, levels, spot, state)

    def test_no_price_condition_outside_buy_and_sell(self):
        for bullet, levels in (
            ("- [HOLD] AMD — trailing stop $140", {"stop": "140"}),
            ("- [AVOID] GOOG — target $300", {"target": "300"}),
            ("- [WATCH] AMD — stop $140", {"stop": "140"}),
        ):
            with self.subTest(bullet=bullet):
                item = one(bullet)
                self.assertNotIn("price_condition", item)
                self.assertEqual(item["levels"], levels)
                self.assertIsNone(db.evaluate_price_condition(item, 100))

    def test_trade_value_is_never_an_entry_price(self):
        for bullet in (
            "- **[ADD] UMAC** — buy 100 sh at market (5% of position, ~$900)",
            "- **[ADD] UMAC** — buy 100 sh at market, ~$900 total",
            "- **[ADD] UMAC** — buy 100 sh at market (2% of NAV, $900)",
            "- **[ADD] UMAC** — buy 100 sh at market (≈$900)",
            "- **[ADD] UMAC** — buy 100 sh at market, ≈ $900",
            "- **[ADD] UMAC** — buy 100 sh at market ($900; 5%)",
            "- **[ADD] UMAC** — buy 100 sh at market, $900 notional",
            "- **[ADD] UMAC** — buy $900 worth at market",
            "- **[ADD] UMAC** — buy a $900 position at market",
        ):
            with self.subTest(bullet=bullet):
                self.check(bullet, "UNCONDITIONAL", {})

    def test_price_inside_a_buy_zone_is_not_awaiting(self):
        for bullet in (
            "- **[ADD] NVDA** — entry $118-$121, buy 5 sh",
            "- **[ADD] NVDA** — buy zone $118 to $121",
        ):
            with self.subTest(bullet=bullet):
                self.assertNotEqual(db.evaluate_price_condition(one(bullet), 120), "AWAITING_TRIGGER")

    def test_no_entry_until_a_level_is_a_waiting_buy(self):
        item = one("- **[ADD] NVDA** — no entry until $130 breaks")
        self.assertEqual(item["price_condition"], "CONDITIONAL", item)
        self.assertNotEqual(db.evaluate_price_condition(item, 120), "CONDITION_MET")

    def test_later_probe_wordings(self):
        for bullet in ("- [ADD] NVDA — Not before earnings", "- [ADD] NVDA — hold off until $130",
                       "- [ADD] NVDA — Hold off until earnings pass", "- [ADD] NVDA — no entry until $130 breaks"):
            with self.subTest(bullet=bullet):
                item = one(bullet)
                self.assertEqual(item.get("price_condition"), "CONDITIONAL", item)
        for bullet in ("- [ADD] NVDA — Hold off; setup expired", "- [ADD] NVDA — setup has expired",
                       "- [BUY] NVDA — NOT recommended, avoid"):
            with self.subTest(bullet=bullet):
                self.assertEqual(one(bullet).get("record_class"), "UNRESOLVED")
        self.check("- [ADD] NVDA — buy 5 sh at market, 3% above VWAP $118", "UNCONDITIONAL", {}, 120, "NO_CONDITION")
        item = one("- [ADD] NVDA — If <= $118 or >= $130, buy 5 sh")
        self.assertEqual(db.evaluate_price_condition(item, 120), "NOT_EVALUABLE", item)
        self.assertNotIn("trigger_op", item)

    def test_buy_zone_forms_are_open_up_to_the_top(self):
        for zone in ("entry $118-$121", "buy zone $118 to $121", "entry between $118 and $121",
                     "buy zone $118\u2013$121", "buy zone $121-$118"):
            with self.subTest(zone=zone):
                item = one(f"- [ADD] NVDA — {zone}, buy 5 sh")
                self.assertEqual((item["price_condition"], item["levels"]), ("LIMIT", {"limit": "121"}), item)
                self.assertEqual(db.evaluate_price_condition(item, 120), "CONDITION_MET")
                self.assertEqual(db.evaluate_price_condition(item, 122), "AWAITING_TRIGGER")

    def test_a_withheld_or_waiting_buy_is_never_an_immediate_buy(self):
        """Any outcome is acceptable except a buy that the backtest would score at the decision-time price."""
        for body in (
            "no buy yet", "not yet", "stand aside", "skip for now", "no new entries (ENH_38)", "vetoed",
            "Do NOT execute", "0 sh (cash floor)", "expired", "trigger not met", "setup is no longer valid",
            "defer until after CPI", "after earnings", "unless VIX spikes", "confirmation needed",
            "subject to RVOL > 1.5", "following a close over 130", "buy stop $130", "5 sh queued for Monday",
            "cash floor blocks this 5 sh add", "consider 5 sh", "cancel the 5 sh order", "5 sh on weakness",
            "do not deploy capital; 5 sh planned", "limit $125, trade suspended", "limit $125, on hold", "not now",
            "5 sh; cash floor blocks this add", "5 sh; do not deploy capital", "5 sh, cancelled", "5 sh, Monday",
            "buy 5 sh at the open", "limit $125; cash floor blocks this add", "no new positions",
            "5 sh with a stop below VWAP once CPI clears", "5 sh, stop below VWAP after earnings",
            "5 sh with a stop below VWAP once it reclaims $125", "buy 5 sh at market; insufficient cash",
            "buy 5 sh at market; no cash available", "buy 5 sh now; exceeds position limit",
            "buy 5 sh at market; cannot be funded", "limit $125, 5 sh; insufficient cash",
            "buy 5 sh at market; cash floor breached", "buy 5 sh now, only while it holds above $125",
        ):
            with self.subTest(body=body):
                scored, _, _ = extract(f"- **[ADD] NVDA** — {body}")
                immediate = [r for r in scored if r["price_condition"] == "UNCONDITIONAL"
                             or db.evaluate_price_condition(r, 120) == "CONDITION_MET"]
                self.assertEqual(immediate, [])

    def test_a_buy_is_immediate_only_when_it_says_so(self):
        for body in ("", " — 10 sh, stop $112, target $160", " — buy 5% now", " — starter position", " — at market, stop below $100",
                     " — buy 10 sh; stop if it closes below $100", " — never add to losers; buy 5 sh now",
                     " — no position currently; buy 5 sh at market", " — buy 5 sh now; support at $115",
                     " — buy 5 sh now; resistance at $130", " — buy 5 sh now, holding above $115",
                     " — buy 5 sh now; VWAP support at $115", " — buy 5 sh at market; 50-day at $115",
                     " — buy 5 sh now — no room above resistance", " — 5 sh now; stop if it closes below the 50-day"):
            with self.subTest(body=body):
                self.assertEqual(one(f"- **[BUY] NVDA**{body}").get("price_condition"), "UNCONDITIONAL")
        for body in ("once it reclaims the 50-day SMA with a stop at $110", "above the 200-day SMA", "10 sh after earnings",
                     "stop $110 once it reclaims the 50-day", "at market after CPI", "5 sh on a breakout", "buy stop $130"):
            with self.subTest(body=body):
                item = one(f"- **[BUY] NVDA** — {body}")
                self.assertEqual(item["price_condition"], "CONDITIONAL", item)
        for body in ("strong momentum", "up 5% this week", "limit $0.00", "limit $99999999"):
            with self.subTest(body=body):
                self.assertEqual(one(f"- **[BUY] NVDA** — {body}")["price_condition"], "UNCLEAR")

    def test_ordinary_wording_does_not_withhold_a_buy(self):
        for body in ("does not exceed the position cap", "no cash drag", "no capital raise expected", "no cash floor breach",
                     "insufficient sellers overhead", "earnings beat over the Street limit", "stop set after fill at $112",
                     "stop to be placed once filled at $112", "stop moves to breakeven after T1 at $150",
                     "raise stop to breakeven once it clears $130"):
            with self.subTest(body=body):
                item = one(f"- [ADD] NVDA — buy 5 sh limit $121; {body}")
                self.assertEqual((item["price_condition"], item["levels"]["limit"]), ("LIMIT", "121"), item)
                self.assertEqual(db.evaluate_price_condition(item, 120), "CONDITION_MET")

    def test_stop_or_target_at_a_described_level_keeps_its_role(self):
        for body, levels in (("limit $121, SL VWAP $115", {"limit": "121", "stop": "115"}),
                             ("limit $121, T1 resistance at $130", {"limit": "121", "target": "130"})):
            with self.subTest(body=body):
                self.assertEqual(one(f"- [ADD] NVDA — {body}")["levels"], levels)

    def test_counts_after_a_price_are_not_ranges(self):
        for bullet, levels in (
            ("- [SELL] NVDA — sell at limit $8.73 — 1,500 sh", {"limit": "8.73"}),
            ("- [TRIM] NVDA — limit $130 - 3 tranches", {"limit": "130"}),
            ("- [TRIM] NVDA — limit $130-3 tranches", {"limit": "130"}),
            ("- [TRIM] NVDA — sell above $130 — 1 of 3", {"trigger": "130"}),
            ("- [TRIM] NVDA — limit $118-121", {"limit": "118"}),
        ):
            with self.subTest(bullet=bullet):
                self.assertEqual(one(bullet)["levels"], levels)

    def test_waiting_buy_below_its_own_stop_is_invalidated(self):
        item = one("- [ADD] NVDA — buy zone $118-$121, stop $115")
        for spot, state in ((110, "INVALIDATED"), (115, "INVALIDATED"), (116, "CONDITION_MET"), (125, "AWAITING_TRIGGER")):
            with self.subTest(spot=spot):
                self.assertEqual(db.evaluate_price_condition(item, spot), state)

        item = one("- [ADD] NVDA — If >= $130, buy 5 sh limit ~$130.20, stop $121")
        self.assertEqual(db.evaluate_price_condition(item, 118), "AWAITING_TRIGGER")

    def test_a_later_sale_is_not_the_buy_limit(self):
        for body in ("initiate 2% position; trim at $150", "buy 5 sh; sell half at $150, exit if it closes below $110"):
            with self.subTest(body=body):
                item = one(f"- [BUY] NVDA — {body}")
                self.assertEqual((item["price_condition"], item["levels"]["target"]), ("UNCONDITIONAL", "150"), item)
                self.assertNotIn("limit", item["levels"])

    def test_a_price_in_the_reason_does_not_make_a_limit_sell_conditional(self):
        plain = [
            ("Sell 5 sh (25%) limit $52.40 — ahead of the $51.90 stop.", {"limit": "52.40", "trigger": "51.90"}),
            ("Sell 5 sh limit $52.40 — failing to reclaim $53.10 VWAP post-10:30", {"limit": "52.40", "trigger": "53.10"}),
            ("Sell 5 sh limit $52.40 — weak volume (escalate to half if $50 breaks)", {"limit": "52.40", "trigger": "50"}),
            ("At $52.40 limit (sweep $52.30 if unfilled), sell 5 sh — resistance", {"limit": "52.40"}),
            ("Sell 5 sh (50%) limit $52.40–$52.80 and exit remainder if price breaks below $50 — breakdown", {"limit": "52.40", "trigger": "50"}),
        ]
        for body, levels in plain:
            with self.subTest(body=body):
                self.check(f"- **[TRIM] NVDA** — {body}", "LIMIT", levels, 52.60, "CONDITION_MET")
                self.check(f"- **[TRIM] NVDA** — {body}", "LIMIT", levels, 52.10, "AWAITING_TRIGGER")
        waiting = [
            "If <= $53.00, sell 5 sh limit $52.40 — breakdown",
            "Sell 5 sh limit $52.40 on confirmed weakness below $53.00 — cuts risk",
            "Sell 5 sh limit $52.40 — only if it breaks below $51.90",
            "Sell 5 sh limit $52.40 — once it closes below $51.90",
            "Sell 5 sh limit $52.40 — unless it reclaims above $54",
            "Resting limit sell 5 sh at $55 for T1, or sell the same 5 sh if price breaks below $51.90 — harvest",
            "Sell remaining 5 sh limit $52.40 if it drops below $51.90 — exit",
            "Sell 5 sh limit $52.40 — on a break below $51.90",
            "Sell 5 sh limit $52.40 — upon breach of $51.90 stop",
            "Sell 5 sh limit $52.40 — as soon as it breaks below $51.90",
            "Sell 5 sh limit $52.40 — should it break below $51.90",
            "Sell 5 sh limit $52.40 — triggers below $51.90",
            "Sell 5 sh limit $52.40 and exit the rest at $50. Only act if it closes below $51.90",
            "Sell 5 sh limit $52.40 and exit the rest at $50 - only below $51.90",
            "Sell 5 sh limit $52.40 to trim remaining exposure once it breaks $51.90 — exit",
            "Sell 5 sh limit $52.40 on escalation below $51.90 — cuts risk",
            "Sell 5 sh limit $52.40 unless it reclaims VWAP — ahead of the $51.90 stop",
        ]
        for body in waiting:
            with self.subTest(body=body):
                self.check(f"- **[TRIM] NVDA** — {body}", "CONDITIONAL", one(f"- **[TRIM] NVDA** — {body}")["levels"])

    def test_sell_now_keeps_its_protective_stop_as_a_stop(self):
        self.check("- [TRIM] NVDA — 25% now, stop $92 on the rest", "UNCONDITIONAL", {"stop": "92"}, 120, "NO_CONDITION")

    def test_filler_word_is_not_a_ticker(self):
        known = KNOWN | {"ON"}
        for bullet in ("- WAIT FOR EARNINGS NVDA", "- DO NOT BUY MORE NVDA", "- BUY ON WEAKNESS NVDA"):
            with self.subTest(bullet=bullet):
                scored, unscored, _ = extract(bullet, known=known)
                self.assertEqual(scored, [])
                self.assertEqual([(u["ticker"], u["record_class"]) for u in unscored], [("NVDA", "UNRESOLVED")])
        self.assertEqual([r["ticker"] for r in extract("- BUY ON near $70", "- [ADD] ON", known=known)[0]], ["ON", "ON"])

    def test_described_support_is_not_the_buy_level(self):
        for word, levels in (
            ("buy 5 sh now; support at $115", {}), ("near support at $95", {"trigger": "95"}),
            ("buy 5 sh now; VWAP support at $115", {}), ("buy 5 sh now with VWAP support at $115", {}),
            ("buy 5 sh now; call wall at $130", {}), ("pullback to VWAP support at $115", {"trigger": "115"}),
            ("if VWAP support at $115 holds", {"trigger": "115"}), ("at VWAP $115", {"limit": "115"}),
            ("5 sh with a stop below VWAP once it reclaims $125", {"trigger": "125"}),
        ):
            with self.subTest(word=word):
                self.assertEqual(one(f"- [ADD] NVDA — {word}")["levels"], levels)

    def test_immediate_buy_is_kept_beside_a_waiting_one(self):
        service = MagicMock()
        log_reply(service, "- [ADD] NVDA — if above $130, add 5 sh", "- [ADD] NVDA — buy 5 sh now")
        rows = rows_of(service)
        self.assertEqual([r["votes"]["price_condition"] for r in rows], ["UNCONDITIONAL"])
        self.assertEqual([o["price_condition"] for o in rows[0]["votes"]["other_actions"]], ["CONDITIONAL"])

    def test_long_input_is_read_quickly_and_does_not_raise(self):
        started = time.perf_counter()
        for bullet in ("[BUY] NVDA " + "stop $1 " * 3000, "[BUY] NVDA " + "a " * 8000 + "x stop", "[SELL] NVDA " + "$1 " * 4000,
                       "[BUY] NVDA " + "with-" * 8000 + " $1", "[BUY] NVDA " + "stop x " * 8000 + "$1"):
            extract("- " + bullet)
        for head in ("- [BUY]", "- [BUY ON TRIGGER]", "- DO NOT BUY", "- [A BUY B]"):
            extract(head + " " * 20000 + "x")
        self.assertLess(time.perf_counter() - started, 5)

    def test_a_price_ceiling_is_not_an_upward_trigger(self):
        item = one("- **[ADD] NVDA** — not above $110")
        self.assertNotEqual(db.evaluate_price_condition(item, 120), "CONDITION_MET", item)

    def test_invalidation_and_expiry_text_invents_no_state(self):
        item = one("- [HOLD] NVDA — setup invalidated, prior trigger expired")
        votes = log_one_votes("- [HOLD] NVDA — setup invalidated, prior trigger expired")
        for target in (item, votes):
            for key in target:
                self.assertNotRegex(key, "(?i)invalidat|expir")
        self.assertNotIn(item.get("price_condition"), ("INVALIDATED", "EXPIRED"))


def log_one_votes(bullet, **kwargs):
    service = MagicMock()
    log_reply(service, bullet, **kwargs)
    return rows_of(service)[0]["votes"]


class TestLogging(unittest.TestCase):
    def test_rows_outcomes_order_and_one_per_ticker(self):
        service = MagicMock()
        with patch.object(web_server, "build_market_evidence_snapshot", return_value={}) as evidence:
            count, stats = log_reply(
                service,
                "- [WATCH] AMD", "- [EXECUTE] GOOG", "- [DO NOT BUY] RCAT", "- [BUY] ZZZZ",
                "- [HOLD] UMAC", "- [DO NOT BUY] UMAC", "- [BUY] NVDA", "- [HOLD] NVDA", "- [ACCUMULATE] AKAM",
            )
        rows = rows_of(service)
        by_ticker = {r["ticker"]: r for r in rows}
        self.assertEqual(len(rows), len(by_ticker))
        self.assertEqual(count, 3)
        self.assertEqual([r["ticker"] for r in rows[:3]], ["UMAC", "NVDA", "AKAM"])
        expected = {
            "AMD": ("WATCH", "RECOMMENDED", "WATCH"),
            "GOOG": ("UNRESOLVED", "UNRESOLVED", "UNRESOLVED"),
            "ZZZZ": ("UNRESOLVED", "UNRESOLVED", "UNRESOLVED"),
            "RCAT": ("AVOID", "RECOMMENDED", "NEGATED_BUY"),
            "UMAC": ("HOLD", "RECOMMENDED", None),
        }
        for ticker, (action, outcome, record_class) in expected.items():
            with self.subTest(ticker=ticker):
                row = by_ticker[ticker]
                self.assertEqual((row["action_proposed"], row["decision_outcome"], row["votes"].get("record_class")),
                                 (action, outcome, record_class))
        self.assertEqual([o["action"] for o in by_ticker["UMAC"]["votes"]["other_actions"]], ["AVOID"])
        # No evidence or provider work for unscored, untracked or unresolved calls.
        self.assertEqual({c.kwargs["ticker"] for c in evidence.call_args_list}, {"UMAC", "NVDA", "AKAM"})
        # Chat card: no ACCUMULATE, no multi-word, no unscored.
        self.assertEqual([(r["ticker"], r["action"]) for r in stats["recos"]], [("UMAC", "HOLD"), ("NVDA", "BUY")])

    def test_multi_word_calls_stay_off_the_chat_card(self):
        _, stats = log_reply(MagicMock(), "- [BUY ON TRIGGER] NVDA — if above $125", "- [BUY NOW] AMD")
        self.assertEqual(stats["recos"], [])

    def test_waiting_buy_row_keeps_the_defensive_call(self):
        service = MagicMock()
        count, _ = log_reply(service, "- [BUY ON TRIGGER] NVDA — if below $100", "- [TRIM] NVDA")
        rows = rows_of(service)
        self.assertEqual((count, len(rows), rows[0]["action_proposed"]), (1, 1, "TRIM"))
        self.assertEqual([o["action"] for o in rows[0]["votes"]["other_actions"]], ["BUY"])

    def test_unfilled_limit_buy_does_not_displace_a_hold(self):
        for bullet in ("- [BUY] NVDA — limit $100", "- [BUY] NVDA — strong momentum", "- [BUY] NVDA — if above $130"):
            with self.subTest(bullet=bullet):
                service = MagicMock()
                log_reply(service, bullet, "- [HOLD] NVDA", precomputed_analytics={"global_vetoes": [
                    {"rule_id": "ENH_99_TEST", "reason": "hard veto", "action": "BLOCK_ENTRIES"}]})
                rows = rows_of(service)
                self.assertEqual([r["action_proposed"] for r in rows], ["HOLD"])
                self.assertNotIn("active_vetoes", rows[0]["votes"])
                self.assertEqual(rows[0]["votes"]["other_actions"][0]["active_vetoes"], ["ENH_99_TEST"])

    def test_secrets_are_redacted_and_failures_counted(self):
        service = MagicMock()
        service.append_decision_log.side_effect = [None, ValueError("boom")]
        with patch.object(web_server, "redact_secrets", side_effect=lambda v: v.replace("hunter2", "[X]")):
            _, stats = log_reply(service, "- [HOLD] NVDA — hunter2", "- [HOLD] AMD")
        self.assertNotIn("hunter2", rows_of(service)[0]["transcript_text"])
        self.assertEqual((stats["logged_count"], stats["failed_count"]), (1, 1))

    def test_one_failing_row_does_not_stop_others_and_permission_error_propagates(self):
        service = MagicMock()
        service.append_decision_log.side_effect = [ValueError("boom"), None, None]
        count, _ = log_reply(service, "- [BUY] NVDA", "- [HOLD] AMD", "- [WATCH] GOOG")
        self.assertEqual((count, service.append_decision_log.call_count), (1, 3))
        service = MagicMock()
        service.append_decision_log.side_effect = PermissionError("denied")
        with self.assertRaises(PermissionError):
            log_reply(service, "- [BUY] NVDA")

    def test_active_vetoes_and_halted(self):
        hard = {"rule_id": "ENH_99_TEST", "reason": "hard veto", "action": "BLOCK_ENTRIES"}
        advisory = {"rule_id": "IEF_YIELD_ALERT", "reason": "yields", "action": "YIELDS_RISING_RISK"}
        service = MagicMock()
        log_reply(service, "- [BUY] NVDA", "- [TRIM] UMAC", "- [HOLD] AMD",
                  precomputed_analytics={"global_vetoes": [hard, advisory]}, halted=True)
        votes = {r["ticker"]: r["votes"] for r in rows_of(service)}
        self.assertEqual(votes["NVDA"]["active_vetoes"], ["ENH_99_TEST"])
        for ticker in ("UMAC", "AMD"):
            self.assertNotIn("active_vetoes", votes[ticker])
        self.assertTrue(all(v["council_halted"] is True for v in votes.values()))
        cases = [(None, None), ({}, None), ({"global_vetoes": []}, []), ({"global_vetoes": [advisory]}, [])]
        for analytics, expected in cases:
            with self.subTest(analytics=analytics):
                v = log_one_votes("- [BUY] NVDA", precomputed_analytics=analytics)
                self.assertEqual(v.get("active_vetoes"), expected)
                self.assertEqual("active_vetoes" in v, expected is not None)
                self.assertNotIn("council_halted", v)

    def test_trigger_state_recorded_from_the_decision_quote(self):
        cases = [
            ("- [ADD] NVDA — if above $110", {}, "CONDITION_MET"),
            ("- [ADD] NVDA — if above $130", {}, "AWAITING_TRIGGER"),
            ("- [ADD] NVDA", {}, "NO_CONDITION"),
            ("- [ADD] NVDA — if above $110", {"live_state": snapshot({"NVDA": 120.0}, "STALE")}, "DATA_NOT_LIVE"),
        ]
        for bullet, kwargs, state in cases:
            with self.subTest(bullet=bullet, state=state):
                v = log_one_votes(bullet, **kwargs)
                self.assertEqual(v["trigger_state"], state)
                self.assertTrue(v["trigger_evaluated_at_utc"].endswith("+00:00"))


class TestScoringIsolation(unittest.TestCase):
    def run_backtest(self, rows):
        asked = []

        def provider(ticker):
            asked.append(ticker)
            return HIST.get(ticker)

        result = db.backtest_decision_log(rows, history_provider=provider, max_entries=100)
        return result, sorted((e["ticker"], e["action"]) for e in result["entries"]), asked

    def test_which_rows_are_scored(self):
        day = "2026-10-07"
        cases = [  # ticker, action, outcome, votes, scored, isolated counter
            ("UMAC", "WATCH", "RECOMMENDED", {"record_class": "WATCH"}, False, "watch"),
            ("ZZZZ", "UNRESOLVED", "UNRESOLVED", {"record_class": "UNRESOLVED"}, False, "unresolved"),
            ("RCAT", "AVOID", "RECOMMENDED", {"record_class": "NEGATED_BUY"}, False, "negated_buy"),
            ("NVDA", "BUY", "RECOMMENDED", {"price_condition": "CONDITIONAL", "trigger_state": "CONDITION_MET"},
             False, "buy_on_trigger"),
            ("AMD", "ADD", "RECOMMENDED", {"price_condition": "UNCLEAR"}, False, "buy_terms_unclear"),
            ("GOOG", "ACCUMULATE", "RECOMMENDED", {"price_condition": "LIMIT", "trigger_state": "AWAITING_TRIGGER"},
             False, "buy_limit_not_met"),
            ("NVDA", "BUY", "RECOMMENDED", {"price_condition": "LIMIT", "trigger_state": "INVALIDATED"},
             False, "buy_limit_not_met"),
            ("AKAM", "BUY", "RECOMMENDED", {"price_condition": "SOMETHING_NEW"}, False, "buy_terms_unclear"),
            ("UMAC", "BUY", "RECOMMENDED", {"price_condition": "LIMIT", "trigger_state": "CONDITION_MET"}, True, None),
            ("RCAT", "SELL", "RECOMMENDED", {"price_condition": "CONDITIONAL", "trigger_state": "AWAITING_TRIGGER"},
             True, None),
            ("NVDA", "TRIM", "RECOMMENDED", {"price_condition": "UNCLEAR"}, True, None),
            ("AMD", "HOLD", "RECOMMENDED", {}, True, None),
            ("GOOG", "BUY", "RECOMMENDED", {"source": "old"}, True, None),
        ]
        for ticker, action, outcome, votes, scored, counter in cases:
            with self.subTest(ticker=ticker, action=action, votes=votes):
                result, entries, asked = self.run_backtest([stored(ticker, day, action, outcome, votes)])
                self.assertEqual(entries, [(ticker, action)] if scored else [])
                isolated = result["reconciliation"]["isolated_not_scored"]
                self.assertEqual({k: v for k, v in isolated.items() if v}, {counter: 1} if counter else {})
                self.assertTrue(result["reconciliation"]["reconciled"])
                if not scored:
                    self.assertNotIn(ticker, asked)

    def test_waiting_morning_buy_does_not_displace_the_afternoon_buy(self):
        rows = [
            stored("NVDA", "2026-10-07", "BUY", votes={"price_condition": "CONDITIONAL"}, hour=14),
            stored("NVDA", "2026-10-07", "BUY", votes={"price_condition": "UNCONDITIONAL"}, hour=19),
        ]
        result, entries, _ = self.run_backtest(rows)
        self.assertEqual(entries, [("NVDA", "BUY")])
        self.assertEqual(result["reconciliation"]["isolated_not_scored"]["buy_on_trigger"], 1)
        self.assertEqual(result["reconciliation"]["duplicates_removed"], 0)
        self.assertTrue(result["reconciliation"]["reconciled"])

    def test_sell_side_matches_head_golden_literals(self):
        sa = {"source": "chat_recommendation", "agreement_score_sa": 0.8}
        spec = [("s1", "2026-10-06", "UMAC", "TRIM"), ("s2", "2026-10-07", "RCAT", "SELL"),
                ("s3", "2026-10-08", "AKAM", "EXIT"), ("s4", "2026-10-09", "NVDA", "REDUCE"),
                ("s5", "2026-10-12", "AMD", "LIQUIDATE"), ("s6", "2026-10-13", "GOOG", "HOLD"),
                ("s7", "2026-10-14", "UMAC", "AVOID"), ("s8", "2026-10-15", "RCAT", "REJECT"),
                ("s9", "2026-10-16", "AKAM", "HOLD"), ("s9", "2026-10-16", "AKAM", "TRIM"),
                ("s10", "2026-10-06", "UMAC", "TRIM")]
        rows = [stored(t, d, a, votes=dict(sa), session=s) for s, d, t, a in spec]
        result, _, _ = self.run_backtest(rows)
        got = [(e["date"], e["ticker"], e["action"], e["hit"], e["gross_directional_ret_5d_pct"],
                e["net_directional_ret_5d_pct"], e["entry_price"]) for e in result["entries"]]
        self.assertEqual(sorted(got), [
            ("2026-10-06", "UMAC", "TRIM", False, -7.61, -8.18, 9.85),
            ("2026-10-07", "RCAT", "SELL", True, 3.44, 2.87, 11.64),
            ("2026-10-08", "AKAM", "EXIT", False, -0.55, -1.12, 90.9),
            ("2026-10-09", "NVDA", "REDUCE", True, 1.27, 0.7, 118.2),
            ("2026-10-12", "AMD", "LIQUIDATE", False, -2.1, -2.67, 142.8),
            ("2026-10-13", "GOOG", "HOLD", False, -0.72, -0.72, 278.5),
            ("2026-10-14", "UMAC", "AVOID", False, -7.39, -7.39, 10.15),
            ("2026-10-15", "RCAT", "REJECT", True, 3.58, 3.58, 11.16),
        ])
        recon = result["reconciliation"]
        self.assertEqual((recon["total_logged"], recon["duplicates_removed"], recon["conflicting_rows_excluded"],
                          recon["reconciled"]), (11, 1, 2, True))
        self.assertEqual(result["conflicting_sessions"], [
            {"actions": ["HOLD", "TRIM"], "date": "2026-10-16", "row_count": 2, "session_id": "s9", "ticker": "AKAM"}])

    def test_sell_reply_matches_head_golden_literals(self):
        got = db.extract_chat_recommendations("\n".join([
            "### Actionable Recommendations",
            "- [TRIM] UMAC - sell 25% at limit $11.00, stop $9.00", "- [SELL] RCAT - on a break below $11.00",
            "- [EXIT] AKAM - close", "- [REDUCE] NVDA - do not buy the dip",
            "- [HOLD] AMD - hold", "- [AVOID] GOOG - avoid",
        ]))
        self.assertEqual([(r["action"], r["ticker"], r["level"], r["text"]) for r in got], [
            ("TRIM", "UMAC", 11.0, "[TRIM] UMAC - sell 25% at limit $11.00, stop $9.00"),
            ("SELL", "RCAT", 11.0, "[SELL] RCAT - on a break below $11.00"),
            ("EXIT", "AKAM", None, "[EXIT] AKAM - close"),
            ("REDUCE", "NVDA", None, "[REDUCE] NVDA - do not buy the dip"),
            ("HOLD", "AMD", None, "[HOLD] AMD - hold"),
            ("AVOID", "GOOG", None, "[AVOID] GOOG - avoid"),
        ])


class TestRoundTrips(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        manager = DatabaseManager(os.path.join(temp.name, "t.db"), profile=PRIMARY_FINANCIAL_PROFILE)
        with manager.connection() as conn:
            SchemaMigrator.initialize_core_schema(conn)
        os.makedirs(os.path.join(temp.name, "context"))
        self.services = {
            "json": PersistenceService(adapter=JsonPersistenceAdapter(base_dir=temp.name)),
            "sqlite": PersistenceService(adapter=SqlitePersistenceAdapter(manager, base_ssot_path=None)),
        }
        for service in self.services.values():
            self.addCleanup(service.close)

    def test_new_legacy_missing_and_invalid_rows(self):
        legacy = [
            stored("GOOG", "2026-10-07", "BUY", votes={"source": "chat_recommendation", "level": 270.0}),
            stored("AMD", "2026-10-07", "HOLD", votes={}),
        ]
        invalid = [
            stored("AKAM", "2026-10-07", "BUY", votes={"price_condition": 7, "levels": "abc", "trigger_state": []}),
            stored("RCAT", "2026-10-07", "SELL", votes={"price_condition": "??", "record_class": 5, "levels": None}),
        ]
        for name, service in self.services.items():
            with self.subTest(adapter=name):
                for row in legacy + invalid:
                    service.append_decision_log(dict(row))
                before = json.dumps(service.get_decision_log(), sort_keys=True, default=str)
                log_reply(service, "- [ADD] NVDA — If <= $1,200.5000, buy 1 sh limit ~$119.10, stop $100.00")
                rows = service.get_decision_log()
                votes = rows[-1]["votes"]
                self.assertEqual(votes["levels"], {"trigger": "1200.5000", "limit": "119.10", "stop": "100.00"})
                self.assertEqual((votes["price_condition"], votes["trigger_state"], votes["trigger_op"]),
                                 ("CONDITIONAL", "AWAITING_TRIGGER", "<="))
                result = db.backtest_decision_log(rows, history_provider=HIST.get, max_entries=100)
                self.assertEqual(sorted(e["ticker"] for e in result["entries"]), ["AMD", "GOOG", "RCAT"])
                self.assertTrue(result["reconciliation"]["reconciled"])
                recent_decisions(rows)
                stored_after = service.get_decision_log()[:-1]
                self.assertEqual(json.dumps(stored_after, sort_keys=True, default=str), before)

    def test_council_context_and_colab_export_omit_unscored_rows(self):
        for name, service in self.services.items():
            with self.subTest(adapter=name):
                log_reply(service, "- [ADD] NVDA — if above $130", "- [HOLD] AMD", "- [WATCH] GOOG",
                          "- [DO NOT BUY] RCAT", "- [EXECUTE] UMAC", "- [BUY] ZZZZ")
                rows = service.get_decision_log()
                self.assertEqual(len(rows), 6)
                recent = {r["ticker"]: r for r in recent_decisions(rows)}
                self.assertEqual(set(recent), {"NVDA", "AMD"})
                self.assertEqual(recent["NVDA"]["price_condition"], "CONDITIONAL")
                self.assertNotIn("price_condition", recent["AMD"])
                bundle = export_colab_bundle(service=service, daily_cache_path="", peak_cache_path="")
                self.assertEqual(sorted(r["ticker"] for r in bundle["decision_log_summary"]), ["AMD", "NVDA"])


class TestAlertOrigin(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = os.path.join(temp.name, "alerts.json")

    def monitor(self):
        return AlertMonitor(state_path=self.path, timing_calendar_path=None)

    RULE = {"ticker": "NVDA", "metric": "price", "op": "<=", "target": 118.5, "label": "Entry: VWAP Pullback"}
    KEYS = ("armed_by_session_id", "recommended_action")

    def test_five_sentinel_entry_labels_are_buys_but_a_manual_rule_is_not_special(self):
        for op, label in (("crosses_above", "Entry: VWAP Reclaim"), ("<=", "Entry: VWAP Pullback"),
                          ("crosses_below", "Entry: Daily Demand OB (FVG)"), ("crosses_above", "Entry: Fib Breakout"),
                          ("crosses_above", "Entry: HOD Breakout")):
            with self.subTest(label=label):
                self.assertEqual(db.infer_alert_action({"source": "sentinel", "op": op, "label": label}), "BUY")
        self.assertEqual(db.infer_alert_action({"source": "manual", "op": "<=", "label": "Entry: VWAP Pullback"}),
                         "TRIM")

        for source, label in (("council", "Entry: VWAP Pullback"), ("sentinel", "Entry: anything else")):
            with self.subTest(source=source, label=label):
                self.assertEqual(db.infer_alert_action({"source": source, "op": "<=", "label": label}),
                                 "BUY" if source == "council" else "TRIM")

    def test_link_stays_on_council_rules_and_matches_direction(self):
        arm = {"armed_by_session_id": "turn-7", "recommended_actions": {("NVDA", Decimal("118.5"), "<="): "ADD"}}
        monitor = self.monitor()
        monitor.add_rule(dict(self.RULE), source="manual")
        self.assertEqual([monitor.upsert_rules([dict(self.RULE)], **arm)["armed"][0][k] for k in self.KEYS], [None, None])
        above = dict(self.RULE, op="crosses_above", label="Level")
        self.assertEqual([monitor.upsert_rules([above], **arm)["armed"][0][k] for k in self.KEYS], ["turn-7", None])
        below = dict(self.RULE, op="crosses_below")
        self.assertEqual([monitor.upsert_rules([below], **arm)["armed"][0][k] for k in self.KEYS], ["turn-7", "ADD"])
        relabelled = monitor.upsert_rules([below], source="sentinel")["armed"][0]
        self.assertEqual([relabelled[k] for k in self.KEYS], [None, None])

    def test_keys_in_a_rule_body_are_ignored(self):
        body = dict(self.RULE, armed_by_session_id="forged", recommended_action="BUY")
        monitor = self.monitor()
        for armed in (monitor.add_rule(body, source="manual"),
                      monitor.upsert_rules([dict(body, target=117)], source="council")["armed"][0]):
            for key in self.KEYS:
                self.assertIsNone(armed.get(key))

    def test_link_survives_reload_reaches_event_and_votes_and_never_writes_a_trade(self):
        self.monitor().upsert_rules(
            [dict(self.RULE)], source="council", armed_by_session_id="turn-7",
            recommended_actions={("NVDA", Decimal("118.50"), "<="): "ADD"},
        )
        monitor = self.monitor()
        events = monitor.evaluate_snapshot(snapshot({"NVDA": 118.0})["tickers"], now_ts=NOON_TS)
        self.assertEqual([events[0][k] for k in self.KEYS], ["turn-7", "ADD"])
        service = MagicMock()
        with patch.object(web_server, "get_persistence_service", return_value=service), \
                patch("fetch_stocks.get_global_state_snapshot", return_value=snapshot({"NVDA": 118.0})):
            self.assertTrue(web_server._log_alert_event(events[0]))
        self.assertEqual([c[0] for c in service.method_calls], ["append_decision_log"])
        row = rows_of(service)[0]
        self.assertEqual((row["decision_outcome"], row["action_proposed"]), ("ALERT_FIRED", "BUY"))
        self.assertEqual([row["votes"][k] for k in self.KEYS], ["turn-7", "ADD"])

    def test_invalid_stored_link_is_dropped_on_load_and_add_rule_clears_it(self):
        monitor = self.monitor()
        monitor.upsert_rules([dict(self.RULE)], armed_by_session_id="turn-7",
                             recommended_actions={("NVDA", Decimal("118.5"), "<="): "ADD"})
        rearmed = monitor.add_rule(dict(self.RULE), source="manual")
        self.assertEqual([rearmed[k] for k in self.KEYS], [None, None])
        for session, action, expected in (("bad id\n", "ADD", [None, None]), ("turn-7", "MOON", ["turn-7", None]),
                                          (5, "ADD", [None, None])):
            with self.subTest(session=session, action=action):
                with open(self.path, "w", encoding="utf-8") as fh:
                    json.dump({"rules": [dict(self.RULE, armed_by_session_id=session, recommended_action=action)]}, fh)
                events = self.monitor().evaluate_snapshot(snapshot({"NVDA": 118.0})["tickers"], now_ts=NOON_TS)
                self.assertEqual([events[0].get(k) for k in self.KEYS], expected)


def _golden_corpus():
    sa = {"source": "chat_recommendation", "agreement_score_sa": 0.8}
    spec = [("s1", "2026-10-06", "UMAC", "TRIM"), ("s2", "2026-10-07", "RCAT", "SELL"),
            ("s3", "2026-10-08", "AKAM", "EXIT"), ("s4", "2026-10-09", "NVDA", "REDUCE"),
            ("s5", "2026-10-12", "AMD", "LIQUIDATE"), ("s6", "2026-10-13", "GOOG", "HOLD")]
    rows = [stored(t, d, a, votes=dict(sa), session=s) for s, d, t, a in spec]
    rows.append(stored("NVDA", "2026-10-07", "TRIM", "ALERT_FIRED", session="a1", votes={
        "source": "alert_sentinel", "alert_source": "analytics", "rule_id": "mandate:ENH_16_F",
        "label": "ENH_16_F", "price": 118.0}))
    rows.append(stored("GOOG", "2026-10-08", "TRIM", "ALERT_FIRED", session="a2", votes={
        "source": "alert_sentinel", "alert_source": "manual", "label": "Stop", "op": "<=",
        "metric": "price", "price": 278.0}))
    return rows


class TestHeadGoldenOutputs(unittest.TestCase):
    def test_alert_backtest(self):
        result = db.backtest_alert_log(_golden_corpus(), history_provider=HIST.get)
        self.assertEqual(
            [(e["date"], e["ticker"], e["action"], e["rule"], e["hit"], e["gross_directional_ret_5d_pct"],
              e["net_directional_ret_5d_pct"]) for e in result["entries"]],
            [("2026-10-07", "NVDA", "TRIM", "mandate:ENH_16_F", True, 0.85, 0.28),
             ("2026-10-08", "GOOG", "TRIM", "manual:price <=", True, 0.22, -0.35)],
        )
        self.assertEqual((result["total_logged"], result["evaluated_count"]), (2, 2))

    def test_sell_signals(self):
        trades = [{"trade_id": "t1", "ticker": "UMAC", "action": "SELL", "side": "SELL", "shares": "1",
                   "price_usd": "10.20", "executed_at_utc": "2026-10-07T15:00:00Z"}]
        result = sell_signal_evaluator.evaluate_sell_signals(
            trades=trades, decision_log=_golden_corpus(), history_provider=HIST.get)
        got = {s["signal_id"]: (s["execution_status"], s["max_drop_avoided_pct"], s["max_upside_missed_pct"])
               for s in result["signals"]}
        self.assertEqual(got, {
            "council:2026-10-06:UMAC:TRIM": ("FOLLOWED", 4.57, 29.44),
            "exec:t1": ("EXECUTED", 6.86, 25.0),
            "council:2026-10-07:RCAT:SELL": ("IGNORED", 29.04, 7.9),
            "alert:2026-10-07:NVDA:mandate:ENH_16_F": ("IGNORED", 11.78, 1.36),
            "council:2026-10-08:AKAM:EXIT": ("IGNORED", 0.88, 8.47),
            "alert:2026-10-08:GOOG:manual:price <=": ("IGNORED", 3.63, 0.4),
            "council:2026-10-09:NVDA:REDUCE": ("IGNORED", 11.93, 0.17),
            "council:2026-10-12:AMD:LIQUIDATE": ("IGNORED", -0.42, 14.99),
        })


class TestBackfill(unittest.TestCase):
    @staticmethod
    def session_row(*bullets):
        return {"id": 1, "session_id": "old-1", "ticker": "SESSION", "votes": {},
                "transcript_text": HEADING + "\n".join(bullets), "timestamp": "2026-10-07T15:00:00+00:00"}

    def test_price_terms_are_carried(self):
        plan = backfill_decision_log.build_backfill(
            [self.session_row("- [ADD] NVDA — If <= $1,100.50, buy 1 sh")], {"NVDA"})
        self.assertEqual(plan[0]["price_terms"],
                         {"price_condition": "CONDITIONAL", "levels": {"trigger": "1100.50"}, "trigger_op": "<="})

    def test_unresolved_row_does_not_make_its_ticker_known(self):
        rows = [
            stored("ZZZZ", "2026-10-06", "UNRESOLVED", "UNRESOLVED", {"record_class": "UNRESOLVED"}),
            self.session_row("- [BUY] ZZZZ", "- [BUY] NVDA"),
        ]
        service = MagicMock()
        service.get_decision_log.return_value = rows
        out = io.StringIO()
        cwd = os.getcwd()
        try:
            with patch("persistence.get_persistence_service", return_value=service), \
                    patch.object(backfill_decision_log, "_known_tickers", return_value={"NVDA"}), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(backfill_decision_log.main([]), 0)
        finally:
            os.chdir(cwd)
        self.assertIn("NVDA", out.getvalue())
        self.assertNotIn("ZZZZ", out.getvalue())
        service.append_decision_log.assert_not_called()


class TestCapabilityDenied(unittest.TestCase):
    def test_denied_write_raises_and_stores_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "context"))
            service = PersistenceService(adapter=JsonPersistenceAdapter(base_dir=tmp))
            with execution_role_context("Python Engineer"), self.assertRaises(PermissionError):
                log_reply(service, "- [BUY] NVDA", "- [WATCH] AMD")
            self.assertEqual(service.get_decision_log(), [])


class TestChatEndpointWiring(_IsolatedChatTestMixin, unittest.TestCase):
    def setUp(self):
        self._setup_isolated_chat_env()
        self.addCleanup(self._teardown_isolated_chat_env)
        self.addCleanup(setattr, web_server, "global_chat_session", web_server.global_chat_session)
        web_server.cancel_event.clear()
        ssot_path = os.path.join(self._isolated_tmp.name, "context", "ssot.json")
        with open(ssot_path, encoding="utf-8") as fh:
            ssot = json.load(fh)
        ssot["portfolio_snapshot"].append({"ticker": "NVDA", "shares": "5.0000", "wac": "90.0000"})
        with open(ssot_path, "w", encoding="utf-8") as fh:
            json.dump(ssot, fh)
        state = dict(snapshot({"NVDA": 100.0, "SPY": 540.0}), financial_state_valid=True,
                     local_storage_state=ssot, timestamp="2026-11-16T12:00:00")
        fetch_stocks.publish_global_state_snapshot(state)

    def chat(self, response):
        with patch("web_server.get_chart_parts", return_value=([], [])), \
                patch("tool_dispatcher.GLOBAL_TOOL_DISPATCHER.execute_multi_turn_session",
                      return_value={"status": "completed", "response": response, "turn_count": 1}), \
                patch.object(web_server.framework, "log"):
            result = web_server.chat_endpoint(web_server.ChatRequest(message="What now?"))
        self.assertEqual(result["status"], "success", result)
        return {r["ticker"]: r for r in web_server.get_persistence_service().get_decision_log()
                if r.get("ticker") in ("NVDA", "SPY")}

    REPLY = HEADING + "- [ADD] NVDA near support at $95\n- [TRIM] SPY above $550"

    def test_armed_alerts_carry_the_turn_and_call_and_fire_in_that_direction(self):
        rows = self.chat(self.REPLY)
        self.assertEqual(set(rows), {"NVDA", "SPY"})
        monitor = web_server.ALERT_MONITOR
        monitor.evaluate_snapshot(snapshot({"NVDA": 100.0, "SPY": 540.0})["tickers"], now_ts=NOON_TS)
        events = monitor.evaluate_snapshot(snapshot({"NVDA": 94.0, "SPY": 551.0})["tickers"], now_ts=NOON_TS + 600)
        fired = {e["ticker"]: e for e in events if e.get("source") == "council"}
        self.assertEqual(set(fired), {"NVDA", "SPY"}, events)
        for ticker, call, direction in (("NVDA", "ADD", "BUY"), ("SPY", "TRIM", "TRIM")):
            with self.subTest(ticker=ticker):
                self.assertEqual(fired[ticker]["armed_by_session_id"], rows[ticker]["session_id"])
                self.assertEqual(fired[ticker]["recommended_action"], call)
                self.assertEqual(db.infer_alert_action(fired[ticker]), direction)
                self.assertNotIn("council_halted", rows[ticker]["votes"])

    def test_described_support_does_not_make_the_alert_a_buy(self):
        rows = self.chat(HEADING + "- [ADD] NVDA — buy 5 sh now; VWAP support at $95")
        self.assertEqual(rows["NVDA"]["votes"]["price_condition"], "UNCONDITIONAL")
        monitor = web_server.ALERT_MONITOR
        monitor.evaluate_snapshot(snapshot({"NVDA": 100.0})["tickers"], now_ts=NOON_TS)
        events = [e for e in monitor.evaluate_snapshot(snapshot({"NVDA": 94.0})["tickers"], now_ts=NOON_TS + 600)
                  if e.get("source") == "council"]
        self.assertTrue(events)
        for event in events:
            self.assertIsNone(event.get("recommended_action"))
            self.assertEqual(db.infer_alert_action(event), "TRIM")

    def test_halted_turn_is_recorded_as_halted_and_arms_nothing(self):
        payload = json.dumps({"EXECUTION_PAYLOAD": {"runtime_flags": {"halt_active": True}}})
        rows = self.chat(f"{self.REPLY}\n\n```json\n{payload}\n```")
        self.assertEqual({t: r["votes"].get("council_halted") for t, r in rows.items()}, {"NVDA": True, "SPY": True})
        self.assertEqual([r for r in web_server.ALERT_MONITOR.get_dashboard_payload()["rules"]
                          if r.get("source") == "council"], [])


if __name__ == "__main__":
    unittest.main()
