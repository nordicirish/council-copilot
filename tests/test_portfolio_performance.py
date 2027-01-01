"""
Unit tests for Daily Portfolio Gains & Losses (SQLite Core Schema v4,
PortfolioPerformanceRepository, exact-Decimal cash-flow-adjusted TWR/P&L,
historical backfill, 16:30 ET EOD capture, and FastAPI endpoints).
"""

from datetime import date, datetime, timezone
from decimal import Decimal
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_PY_DIR = os.path.join(_REPO_ROOT, "python")
if _PY_DIR not in sys.path:
    sys.path.insert(0, _PY_DIR)
if _REPO_ROOT not in sys.path:
    sys.path.insert(1, _REPO_ROOT)

from python.database.manager import DatabaseManager, PRIMARY_FINANCIAL_PROFILE
from python.database.schema import (
    CORE_SCHEMA_STATEMENTS,
    CURRENT_SCHEMA_VERSION,
    SchemaError,
    SchemaIntegrityError,
    SchemaMigrator,
)
from python.database.repositories.base import ValidationError
from python.database.repositories.unit_of_work import UnitOfWork
from persistence import (
    PersistenceValidationError,
    PersistenceService,
    SqlitePersistenceAdapter,
    configure_persistence,
    reset_persistence_service,
)
import portfolio_performance as pp

NY_TZ = ZoneInfo("America/New_York")


class TestSchemaV4Migration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "v3.db")
        self.mgr = DatabaseManager(self.db_path, profile=PRIMARY_FINANCIAL_PROFILE)

    def tearDown(self):
        try:
            self.mgr.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def _create_v3_database(self, conn: sqlite3.Connection):
        for stmt in CORE_SCHEMA_STATEMENTS:
            if "portfolio_daily_snapshots" in stmt or "portfolio_cash_flows" in stmt:
                continue
            conn.execute(stmt)
        conn.execute(
            "INSERT INTO database_metadata (id, schema_version, db_revision, created_at_utc, last_updated_at_utc) "
            "VALUES (1, 3, 12, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');"
        )
        conn.execute(
            "INSERT INTO portfolio_cash (account_id, currency, amount, last_updated_at_utc) "
            "VALUES ('PRIMARY', 'EUR', '1500.00', '2026-01-01T00:00:00Z');"
        )

    def test_v3_migrates_to_v4_and_preserves_data(self):
        self.assertEqual(CURRENT_SCHEMA_VERSION, 4)
        with self.mgr.connection() as conn:
            self._create_v3_database(conn)
            with self.assertRaises(SchemaIntegrityError):
                SchemaMigrator.verify_core_schema_integrity(conn)
            ver = SchemaMigrator.initialize_core_schema(conn)
            self.assertEqual(ver, 4)
            self.assertEqual(
                conn.execute("SELECT schema_version, db_revision FROM database_metadata").fetchone(),
                (4, 12),
            )
            self.assertEqual(
                conn.execute("SELECT amount FROM portfolio_cash WHERE currency='EUR'").fetchone()[0],
                "1500.00",
            )
            tables = set(SchemaMigrator.get_table_names(conn))
            self.assertIn("portfolio_daily_snapshots", tables)
            self.assertIn("portfolio_cash_flows", tables)
            self.assertTrue(SchemaMigrator.verify_core_schema_integrity(conn))
            self.assertEqual(SchemaMigrator.initialize_core_schema(conn), 4)

    def test_v3_to_v4_rollback_on_failure(self):
        with self.mgr.connection() as conn:
            self._create_v3_database(conn)
            with patch.object(
                SchemaMigrator, "verify_core_schema_integrity", side_effect=SchemaIntegrityError("boom")
            ):
                with self.assertRaises(SchemaError):
                    SchemaMigrator.initialize_core_schema(conn)
            self.assertEqual(
                conn.execute("SELECT schema_version FROM database_metadata").fetchone()[0], 3
            )
            tables = set(SchemaMigrator.get_table_names(conn))
            self.assertNotIn("portfolio_daily_snapshots", tables)
            self.assertNotIn("portfolio_cash_flows", tables)


class TestPortfolioPerformanceEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "perf.db")
        self.mgr = DatabaseManager(self.db_path, profile=PRIMARY_FINANCIAL_PROFILE)
        with self.mgr.connection() as conn:
            SchemaMigrator.initialize_core_schema(conn)
        self.adapter = SqlitePersistenceAdapter(self.mgr, base_ssot_path=os.path.join(self.tmp.name, "ssot.json"))
        self.service = PersistenceService(self.adapter)

    def tearDown(self):
        try:
            self.service.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_repository_rejects_floats_and_preserves_eod_over_backfill(self):
        with UnitOfWork(self.mgr, auto_commit=True) as uow:
            with self.assertRaises(ValidationError):
                uow.portfolio_performance.upsert_snapshots(
                    "PRIMARY",
                    [{
                        "session_date": "2026-11-10",
                        "holdings_value_usd": 1000.5,  # raw float must fail closed
                        "holdings_value_eur": Decimal("909.55"),
                        "cash_eur": Decimal("100.00"),
                        "cash_usd": Decimal("110.00"),
                        "total_equity_usd": Decimal("1110.50"),
                        "total_equity_eur": Decimal("1009.55"),
                        "eurusd_rate": Decimal("1.100000"),
                        "source": "EOD_SNAPSHOT",
                    }],
                )

        # Save an EOD_SNAPSHOT, then attempt BACKFILLED overwrite -> EOD holdings/equity must stay intact
        eod_row = {
            "session_date": "2026-11-10",
            "holdings_value_usd": Decimal("2000.00"),
            "holdings_value_eur": Decimal("1818.18"),
            "cash_eur": Decimal("500.00"),
            "cash_usd": Decimal("550.00"),
            "total_equity_usd": Decimal("2550.00"),
            "total_equity_eur": Decimal("2318.18"),
            "eurusd_rate": Decimal("1.100000"),
            "source": "EOD_SNAPSHOT",
            "positions": [{"ticker": "NVDA", "shares": "10", "close_usd": "200.0000", "market_value_usd": "2000.00"}],
        }
        self.service.upsert_daily_snapshots([eod_row])

        backfill_row = dict(eod_row)
        backfill_row["total_equity_usd"] = Decimal("9999.99")
        backfill_row["source"] = "BACKFILLED"
        self.service.upsert_daily_snapshots([backfill_row], overwrite_eod=False)

        snaps = self.service.list_daily_snapshots()
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0]["source"], "EOD_SNAPSHOT")
        self.assertEqual(snaps[0]["total_equity_usd"], Decimal("2550.00"))

    def test_cash_flow_adjusted_daily_pnl_and_twr_math(self):
        """A €1,000 deposit on day 2 must NOT appear as a +€1,000 market gain."""
        raw = [
            {
                "session_date": "2026-11-09",
                "holdings_value_usd": Decimal("1100.00"),
                "holdings_value_eur": Decimal("1000.00"),
                "cash_eur": Decimal("1000.00"),
                "cash_usd": Decimal("1100.00"),
                "total_equity_usd": Decimal("2200.00"),
                "total_equity_eur": Decimal("2000.00"),
                "eurusd_rate": Decimal("1.100000"),
                "source": "EOD_SNAPSHOT",
                "positions": [{"ticker": "NVDA", "shares": "10", "close_usd": "110.0000", "market_value_usd": "1100.00"}],
            },
            {
                # Day 2: NVDA flat at $110, Owner deposits €1,000 ($1,100) -> equity rises from $2,200 to $3,300
                "session_date": "2026-11-10",
                "holdings_value_usd": Decimal("1100.00"),
                "holdings_value_eur": Decimal("1000.00"),
                "cash_eur": Decimal("2000.00"),
                "cash_usd": Decimal("2200.00"),
                "total_equity_usd": Decimal("3300.00"),
                "total_equity_eur": Decimal("3000.00"),
                "eurusd_rate": Decimal("1.100000"),
                "source": "EOD_SNAPSHOT",
                "positions": [{"ticker": "NVDA", "shares": "10", "close_usd": "110.0000", "market_value_usd": "1100.00"}],
            },
            {
                # Day 3: NVDA rises to $143 (+$330 on 10 shares = +10% on $3,300 equity)
                "session_date": "2026-11-11",
                "holdings_value_usd": Decimal("1430.00"),
                "holdings_value_eur": Decimal("1300.00"),
                "cash_eur": Decimal("2000.00"),
                "cash_usd": Decimal("2200.00"),
                "total_equity_usd": Decimal("3630.00"),
                "total_equity_eur": Decimal("3300.00"),
                "eurusd_rate": Decimal("1.100000"),
                "source": "EOD_SNAPSHOT",
                "positions": [{"ticker": "NVDA", "shares": "10", "close_usd": "143.0000", "market_value_usd": "1430.00"}],
            },
        ]
        flows = [
            {"session_date": "2026-11-10", "amount_eur": Decimal("1000.00"), "amount_usd": Decimal("1100.00"), "eurusd_rate": Decimal("1.100000")},
        ]
        spy = {date(2026, 11, 9): Decimal("500.0000"), date(2026, 11, 10): Decimal("505.0000"), date(2026, 11, 11): Decimal("510.0500")}
        chain = pp.compute_snapshot_chain(raw, cash_flows=flows, trades=[], spy_closes=spy)

        self.assertEqual(len(chain), 3)
        self.assertIsNone(chain[0]["daily_pnl_usd"])
        # Day 2 deposit day: true market P&L = $0.00 and daily return = 0.00%
        self.assertEqual(chain[1]["external_cash_flow_eur"], Decimal("1000.00"))
        self.assertEqual(chain[1]["daily_pnl_usd"], Decimal("0.00"))
        self.assertEqual(chain[1]["daily_pnl_eur"], Decimal("0.00"))
        self.assertEqual(chain[1]["daily_return_pct"], Decimal("0.00"))
        self.assertEqual(chain[1]["cumulative_twr_pct"], Decimal("0.00"))
        # Day 3 gain day: +$330 on $3,300 = +10.00%
        self.assertEqual(chain[2]["daily_pnl_usd"], Decimal("330.00"))
        self.assertEqual(chain[2]["daily_pnl_eur"], Decimal("300.00"))
        self.assertEqual(chain[2]["daily_return_pct"], Decimal("10.00"))
        self.assertEqual(chain[2]["cumulative_twr_pct"], Decimal("10.00"))
        # Per-ticker attribution on day 3 shows NVDA +$330
        self.assertEqual(chain[2]["positions"][0]["ticker"], "NVDA")
        self.assertEqual(chain[2]["positions"][0]["daily_pnl_usd"], "330.00")

    def test_manual_basket_cash_edit_auto_logs_cash_flow_while_trade_does_not(self):
        # Initial portfolio setup (no prior cash row -> no BASKET_EDIT flow)
        self.service.save_portfolio_basket(
            portfolio=[{"ticker": "NVDA", "shares": Decimal("10"), "wac": Decimal("100.00")}],
            unallocated_cash_eur=Decimal("1000.00"),
            unallocated_cash_usd=Decimal("1100.00"),
        )
        self.assertEqual(len(self.service.list_cash_flows()), 0)

        # Manual deposit of €500 via Edit Holdings & Cash -> auto-records BASKET_EDIT DEPOSIT
        self.service.save_portfolio_basket(
            portfolio=[{"ticker": "NVDA", "shares": Decimal("10"), "wac": Decimal("100.00")}],
            unallocated_cash_eur=Decimal("1500.00"),
            unallocated_cash_usd=Decimal("1650.00"),
        )
        flows = self.service.list_cash_flows()
        self.assertEqual(len(flows), 1)
        self.assertEqual(flows[0]["source"], "BASKET_EDIT")
        self.assertEqual(flows[0]["flow_type"], "DEPOSIT")
        self.assertEqual(flows[0]["amount_eur"], Decimal("500.00"))

        # Recording a SELL trade changes cash via record_trade (NOT save_portfolio_basket) -> still 1 cash flow
        self.service.record_trade(
            {
                "ticker": "NVDA",
                "side": "SELL",
                "shares": Decimal("2"),
                "price_usd": Decimal("130.00"),
                "eurusd_rate": Decimal("1.10"),
                "executed_at_utc": "2026-11-12T15:00:00Z",
            },
        )
        self.assertEqual(len(self.service.list_cash_flows()), 1)

    def test_backfill_reconstructs_historical_holdings_from_trades(self):
        # Setup initial holdings, then record a BUY on Nov 11
        self.service.save_portfolio_basket(
            portfolio=[{"ticker": "NVDA", "shares": Decimal("10"), "wac": Decimal("100.00")}],
            unallocated_cash_eur=Decimal("2000.00"),
            unallocated_cash_usd=Decimal("2200.00"),
        )
        self.service.record_trade(
            {
                "ticker": "NVDA",
                "side": "BUY",
                "shares": Decimal("5"),
                "price_usd": Decimal("110.00"),
                "eurusd_rate": Decimal("1.10"),
                "executed_at_utc": "2026-11-11T15:00:00Z",
            },
        )

        hist = {
            "SPY": {
                date(2026, 11, 9): Decimal("500.0000"),
                date(2026, 11, 10): Decimal("505.0000"),
                date(2026, 11, 11): Decimal("510.0000"),
                date(2026, 11, 12): Decimal("515.0000"),
            },
            "NVDA": {
                date(2026, 11, 9): Decimal("100.0000"),
                date(2026, 11, 10): Decimal("105.0000"),
                date(2026, 11, 11): Decimal("110.0000"),
                date(2026, 11, 12): Decimal("120.0000"),
            },
        }
        fx_hist = {d: Decimal("1.100000") for d in hist["SPY"]}
        now_ny = datetime(2026, 11, 12, 17, 0, tzinfo=NY_TZ)

        res = pp.backfill_daily_snapshots(
            self.service,
            lookback_sessions=10,
            history_provider=lambda s: hist.get(s, {}),
            fx_history_provider=lambda: fx_hist,
            live_fx_provider=lambda: Decimal("1.100000"),
            now=now_ny,
        )
        self.assertEqual(res["status"], "success")
        snaps = self.service.list_daily_snapshots()
        self.assertEqual(len(snaps), 4)
        # Before the Nov 11 buy (Nov 10): shares should be reversed back to 10 (10 * $105 = $1,050)
        nov10 = next(s for s in snaps if s["session_date"] == "2026-11-10")
        self.assertEqual(nov10["holdings_value_usd"], Decimal("1050.00"))
        self.assertEqual(nov10["cash_eur"], Decimal("2000.00"))
        # On Nov 11 (after buy of 5 shares at $110 = €500): 15 shares * $110 = $1,650, cash = €1,500
        nov11 = next(s for s in snaps if s["session_date"] == "2026-11-11")
        self.assertEqual(nov11["holdings_value_usd"], Decimal("1650.00"))
        self.assertEqual(nov11["cash_eur"], Decimal("1500.00"))

        # Report with live intraday today point (Nov 13)
        report = pp.build_portfolio_performance_report(
            self.service,
            range_key="1M",
            include_live=True,
            live_quotes={"NVDA": Decimal("125.0000")},
            live_spy_price=Decimal("520.0000"),
            live_fx=Decimal("1.100000"),
            now=datetime(2026, 11, 13, 12, 0, tzinfo=NY_TZ),
        )
        self.assertEqual(report["status"], "ready")
        self.assertTrue(report["coverage"]["has_live_today"])
        self.assertEqual(report["days"][-1]["session_date"], "2026-11-13")
        self.assertEqual(report["days"][-1]["source"], "LIVE_TODAY")

    def test_1630_et_session_gating(self):
        # 16:25 ET on Wednesday -> still Tuesday's completed session
        wed_pre = datetime(2026, 11, 11, 16, 25, tzinfo=NY_TZ)
        self.assertEqual(pp.last_completed_session(wed_pre), date(2026, 11, 10))
        # 16:30 ET on Wednesday -> Wednesday is completed
        wed_post = datetime(2026, 11, 11, 16, 30, tzinfo=NY_TZ)
        self.assertEqual(pp.last_completed_session(wed_post), date(2026, 11, 11))
        # Saturday -> Friday
        sat = datetime(2026, 11, 14, 10, 0, tzinfo=NY_TZ)
        self.assertEqual(pp.last_completed_session(sat), date(2026, 11, 13))
        # Naive ISO datetimes are rejected fail-closed; bare dates and aware UTC/ET are accepted
        self.assertIsNone(pp._parse_iso_to_ny_date("2026-11-11T15:00:00"))
        self.assertIsNone(pp._parse_iso_to_ny_date("2026-11-11T15:00:00-00:00"))
        self.assertEqual(pp._parse_iso_to_ny_date("2026-11-11"), date(2026, 11, 11))
        self.assertEqual(pp._parse_iso_to_ny_date("2026-11-11T15:00:00Z"), date(2026, 11, 11))

    def test_last_completed_session_skips_exchange_holidays(self):
        for now, expected in (
            (datetime(2027, 1, 1, 17, 0, tzinfo=NY_TZ), date(2026, 12, 31)),  # New Year's Day, after 16:30
            (datetime(2027, 1, 4, 9, 0, tzinfo=NY_TZ), date(2026, 12, 31)),  # Monday morning after it
            (datetime(2027, 1, 4, 16, 30, tzinfo=NY_TZ), date(2027, 1, 4)),
            (datetime(2026, 12, 28, 9, 0, tzinfo=NY_TZ), date(2026, 12, 24)),  # Christmas plus a weekend
            (datetime(2026, 11, 26, 20, 0, tzinfo=NY_TZ), date(2026, 11, 25)),  # Thanksgiving
        ):
            with self.subTest(now=now):
                self.assertEqual(pp.last_completed_session(now), expected)

    def test_holiday_saves_no_snapshot_and_shows_no_live_day(self):
        closes = {date(2026, 12, 30): Decimal("118.00"), date(2026, 12, 31): Decimal("120.00")}
        fx = {d: Decimal("1.100000") for d in closes}

        def scheduler_check():
            return pp.run_scheduled_eod_capture(
                self.service,
                now=datetime(2027, 1, 1, 17, 0, tzinfo=NY_TZ),
                history_provider=lambda _sym: closes,
                fx_history_provider=lambda: fx,
                live_quote_provider=lambda _sym: Decimal("120.00"),
                live_fx_provider=lambda: Decimal("1.100000"),
            )

        self.assertEqual(scheduler_check()["status"], "success")
        self.assertTrue(scheduler_check()["already_captured"])
        rows = self.service.list_daily_snapshots(limit=50)
        self.assertEqual(str(rows[-1]["session_date"]), "2026-12-31")

        def live_days(now):
            report = pp.build_portfolio_performance_report(
                self.service, range_key="1M", include_live=True,
                live_quotes={"NVDA": Decimal("125.0000")}, live_spy_price=Decimal("520.0000"),
                live_fx=Decimal("1.100000"), now=now,
            )
            return [d["session_date"] for d in report["days"] if d["source"] == "LIVE_TODAY"]

        self.assertEqual(live_days(datetime(2027, 1, 1, 12, 0, tzinfo=NY_TZ)), [])
        self.assertEqual(live_days(datetime(2027, 1, 4, 12, 0, tzinfo=NY_TZ)), ["2027-01-04"])

    def test_stray_holiday_row_does_not_cause_recaptures(self):
        closes = {date(2026, 12, 31): Decimal("120.00"), date(2027, 1, 1): Decimal("120.00")}
        providers = dict(
            history_provider=lambda _sym: closes,
            fx_history_provider=lambda: {d: Decimal("1.100000") for d in closes},
            live_fx_provider=lambda: Decimal("1.100000"),
        )
        now = datetime(2027, 1, 1, 17, 0, tzinfo=NY_TZ)
        for day in sorted(closes):  # the second row is what the code before the holiday fix saved
            self.assertEqual(pp.capture_eod_snapshot(self.service, session_date=day, now=now, **providers)["status"], "success")
        before = self.service.list_daily_snapshots(limit=50)
        self.assertEqual(str(before[-1]["session_date"]), "2027-01-01")
        self.assertTrue(pp.run_scheduled_eod_capture(self.service, now=now, **providers)["already_captured"])
        self.assertEqual(self.service.list_daily_snapshots(limit=50), before)

    def test_cash_flow_validation_and_delete(self):
        created = self.service.record_cash_flow(
            {"flow_type": "WITHDRAWAL", "amount_eur": "250.00", "session_date": "2026-11-10", "eurusd_rate": "1.10"},
        )
        self.assertEqual(created["amount_eur"], Decimal("-250.00"))
        self.assertEqual(created["amount_usd"], Decimal("-275.00"))

        with self.assertRaises(PersistenceValidationError):
            self.service.record_cash_flow(
                {"flow_type": "DEPOSIT", "amount_eur": 100.5},  # raw float rejected
            )

        deleted = self.service.delete_cash_flow(created["flow_id"])
        self.assertEqual(deleted["flow_id"], created["flow_id"])
        self.assertEqual(len(self.service.list_cash_flows()), 0)


class TestPortfolioPerformanceApiRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "api_perf.db")
        self.mgr = DatabaseManager(self.db_path, profile=PRIMARY_FINANCIAL_PROFILE)
        with self.mgr.connection() as conn:
            SchemaMigrator.initialize_core_schema(conn)
        self.adapter = SqlitePersistenceAdapter(self.mgr, base_ssot_path=os.path.join(self.tmp.name, "ssot.json"))
        self.service = PersistenceService(self.adapter)

    def tearDown(self):
        try:
            self.service.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_cash_flow_and_performance_and_sell_signal_endpoints(self):
        from fastapi.testclient import TestClient
        import fetch_stocks
        import web_server

        headers = {
            "Origin": "http://127.0.0.1:8000",
            fetch_stocks.LOCAL_SESSION_TOKEN_HEADER: fetch_stocks.get_local_session_token(),
        }
        self.service.upsert_daily_snapshots(
            [
                {
                    "session_date": "2026-11-09",
                    "holdings_value_usd": Decimal("1100.00"),
                    "holdings_value_eur": Decimal("1000.00"),
                    "cash_eur": Decimal("1000.00"),
                    "cash_usd": Decimal("1100.00"),
                    "total_equity_usd": Decimal("2200.00"),
                    "total_equity_eur": Decimal("2000.00"),
                    "eurusd_rate": Decimal("1.100000"),
                    "source": "EOD_SNAPSHOT",
                },
                {
                    "session_date": "2026-11-10",
                    "holdings_value_usd": Decimal("1210.00"),
                    "holdings_value_eur": Decimal("1100.00"),
                    "cash_eur": Decimal("1000.00"),
                    "cash_usd": Decimal("1100.00"),
                    "total_equity_usd": Decimal("2310.00"),
                    "total_equity_eur": Decimal("2100.00"),
                    "eurusd_rate": Decimal("1.100000"),
                    "daily_pnl_usd": Decimal("110.00"),
                    "daily_pnl_eur": Decimal("100.00"),
                    "daily_return_pct": Decimal("5.00"),
                    "cumulative_twr_pct": Decimal("5.00"),
                    "source": "EOD_SNAPSHOT",
                },
            ],
        )

        client = TestClient(web_server.app)
        with patch.object(web_server, "get_persistence_service", return_value=self.service), \
             patch.object(web_server, "_live_quote_maps", return_value=({}, {}, None)), \
             patch.object(pp, "_default_close_history_provider", return_value={}):
            r_perf = client.get("/api/portfolio/performance?range=3M&include_live=false")
            self.assertEqual(r_perf.status_code, 200)
            body = r_perf.json()
            self.assertEqual(body["status"], "ready")
            self.assertEqual(len(body["days"]), 2)
            self.assertAlmostEqual(body["summary"]["period_pnl_usd"], 110.0, places=2)
            self.assertAlmostEqual(
                body["summary"]["end_equity_usd"] - body["summary"]["start_equity_usd"] - body["summary"]["net_external_cash_flow_usd"],
                body["summary"]["period_pnl_usd"],
                places=2,
            )

            # GET /api/portfolio/performance stays strictly read-only even on an empty DB
            with patch.object(pp, "backfill_daily_snapshots") as mock_bf, \
                 patch.object(self.service, "list_daily_snapshots", return_value=[]):
                r_empty = client.get("/api/portfolio/performance?range=3M&include_live=false")
                self.assertEqual(r_empty.status_code, 200)
                self.assertEqual(r_empty.json()["status"], "empty")
                mock_bf.assert_not_called()

            r_cf_post = client.post(
                "/api/portfolio/cash_flows",
                json={"flow_type": "DEPOSIT", "amount_eur": "500.00", "session_date": "2026-11-10", "eurusd_rate": "1.10"},
                headers=headers,
            )
            self.assertEqual(r_cf_post.status_code, 200)
            fid = r_cf_post.json()["cash_flow"]["flow_id"]

            r_cf_list = client.get("/api/portfolio/cash_flows")
            self.assertEqual(r_cf_list.status_code, 200)
            self.assertEqual(len(r_cf_list.json()["cash_flows"]), 1)

            r_cf_del = client.delete(f"/api/portfolio/cash_flows/{fid}", headers=headers)
            self.assertEqual(r_cf_del.status_code, 200)

            r_sell = client.get("/api/analytics/sell_signals?source=ALL&horizon=current")
            self.assertEqual(r_sell.status_code, 200)
            self.assertEqual(r_sell.json()["status"], "ready")

            ev = web_server._build_review_evidence(limit=10)
            self.assertIn("sell_signal_evaluation", ev)
            self.assertTrue(ev["sell_signal_evaluation"]["redacted"])


if __name__ == "__main__":
    unittest.main()
