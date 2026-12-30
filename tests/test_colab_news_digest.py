"""Stage 3 (Use Case 1): Colab Pro L4 News & Earnings-Call Digest (500+ tickers)."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "python"))

import colab_calibration  # noqa: E402
import colab_jobs  # noqa: E402
import colab_mcp_client  # noqa: E402
from colab_workers import news_digest_worker as ndw  # noqa: E402

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


def _snap(path):
    with open(path, "rb") as f:
        return os.stat(path).st_mtime_ns, f.read()


def _headline_fetcher(sym):
    fresh = NOW - timedelta(hours=3)
    old = NOW - timedelta(hours=200)
    if sym == "NVDA":
        return [
            {"title": "NVIDIA beats Q3 earnings estimates, raises guidance", "summary": "", "published": fresh},
            {"title": "Ancient NVDA story", "summary": "", "published": old},
        ]
    if sym == "QUIET":
        return []
    if sym.startswith("U"):
        return [{"title": f"{sym} plunges after downgrade", "summary": "", "published": fresh}]
    return [{"title": f"{sym} trades flat", "summary": "", "published": fresh}]


def _scorer(texts):
    out = []
    for t in texts:
        low = t.lower()
        if "beats" in low:
            out.append({"label": "positive", "score": 0.9})
        elif "plunges" in low:
            out.append({"label": "negative", "score": 0.8})
        else:
            out.append({"label": "neutral", "score": 0.7})
    return out


class _FakeDigester:
    model_id = "google/gemma-4-26b-a4b-it"
    available = True

    def __init__(self, clock=None, step=0.0):
        self.calls = []
        self._clock = clock
        self._step = step

    def __call__(self, batch):
        self.calls.append(batch)
        if self._clock is not None:
            self._clock.t += self._step
        out = []
        for msgs in batch:
            sym = msgs[1]["content"].split("\n", 1)[0].replace("Ticker: ", "")
            out.append({"one_line_summary": f"{sym} digest", "sentiment_score": 0.5,
                        "catalyst_type": "earnings", "earnings_call_tone": "bullish"})
        return out


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _inputs(n_universe=30, **opts):
    return {
        "symbols": ["NVDA", "PLTR", "QUIET"],
        "priority_symbols": ["NVDA", "PLTR"],
        "options": {"universe_size": n_universe, **opts},
    }


def _universe(n):
    return [f"U{i:03d}" for i in range(n)] + [f"T{i:03d}" for i in range(n)]


def _run(**kw):
    kw.setdefault("universe_fetcher", _universe)
    kw.setdefault("headline_fetcher", _headline_fetcher)
    kw.setdefault("sentiment_scorer", _scorer)
    kw.setdefault("sec_snippet_fetcher", lambda s: "Revenue rose 40% year over year." if s == "NVDA" else None)
    kw.setdefault("now", NOW)
    inputs = kw.pop("inputs", _inputs())
    return ndw.run_news_digest_job(inputs, **kw)


def _valid_artifact(n=3):
    tickers = {f"T{i:03d}": {"finbert_sentiment": 0.1, "headline_count": 2, "top_headline": f"T{i:03d} headline"} for i in range(n)}
    tickers["NVDA"] = {"finbert_sentiment": 0.9, "headline_count": 1, "top_headline": "NVIDIA beats",
                       "one_line_summary": "NVIDIA beat estimates.", "sentiment_score": 0.7,
                       "catalyst_type": "earnings", "earnings_call_tone": "bullish", "llm_reviewed": True}
    return {"schema_version": "2.0", "generated_at_utc": "2026-11-24T15:00:00Z", "source": "google_colab_mcp",
            "model_used": "google/gemma-4-26b-a4b-it+ProsusAI/finbert", "universe_size": 550, "lookback_hours": 48,
            "tickers": tickers}


class TestCompanyList(unittest.TestCase):
    CSV = "Symbol,Security\n" + "".join(f"ZQ{i},Co {i}\n" for i in range(450))
    HTML = ("<table><tr><th>Year</th></tr><tr><td>2026</td></tr></table><table><tr><th>Symbol</th></tr>"
            + "".join(f"<tr><td>ZQ{i}</td></tr>" for i in range(450)) + "</table>")

    def test_full_list_is_read_with_a_named_client(self):
        with patch.object(ndw, "urlopen") as opened:
            opened.return_value.__enter__.return_value.read.return_value = self.HTML.encode()
            universe = ndw.fetch_public_universe()
        self.assertIn("ZQ449", universe)
        # The default Python client name is refused with HTTP 403.
        self.assertNotIn("python", opened.call_args[0][0].get_header("User-agent").lower())

    def test_backup_list_is_used_when_wikipedia_refuses(self):
        def page(url):
            if "wikipedia" in url:
                raise OSError("HTTP Error 403")
            return self.CSV

        with patch.object(ndw, "_fetch_page", side_effect=page):
            self.assertIn("ZQ449", ndw.fetch_public_universe())

    def test_notes_say_when_only_the_built_in_list_was_used(self):
        note = "full company list could not be loaded"
        inputs = _inputs(n_universe=550)
        with patch.object(ndw, "_fetch_page", side_effect=OSError("HTTP Error 403")):
            out = _run(inputs=inputs, universe_fetcher=ndw.fetch_public_universe, llm_digester=_FakeDigester())
        self.assertIn(note, colab_calibration.validate_news_digest_artifact(out)["notes"])
        self.assertNotIn(note, _run(inputs=inputs, llm_digester=_FakeDigester())["notes"])


class TestModelLoading(unittest.TestCase):
    def test_nothing_is_installed_without_a_suitable_gpu(self):
        with patch.object(ndw, "_ensure_bitsandbytes") as install, patch.object(ndw, "_gpu_mem_gb", return_value=0.0):
            self.assertFalse(ndw.BatchedLlmDigester([]).available)
            _run()
        install.assert_not_called()

    def test_missing_package_is_installed_and_a_load_error_reaches_the_notes(self):
        transformers = MagicMock()
        transformers.AutoTokenizer.from_pretrained.side_effect = OSError("model not reachable")
        with patch.object(ndw.importlib.util, "find_spec", return_value=None), \
                patch.object(ndw, "subprocess") as sub, \
                patch.object(ndw, "_gpu_mem_gb", return_value=15.0), \
                patch.dict(sys.modules, {"torch": MagicMock(), "transformers": transformers}):
            notes = _run()["notes"]
        self.assertEqual(sub.run.call_args[0][0][-1], "bitsandbytes")
        self.assertIn("model not reachable", notes)


class TestHeadlineSource(unittest.TestCase):
    def test_headlines_come_from_search_and_match_the_ticker(self):
        stories = [
            {"title": "What Mastercard (MA) Doubters Overlooked", "providerPublishTime": 1795999999, "relatedTickers": ["V", "MA"]},
            {"title": "Another company", "providerPublishTime": 1795999999, "relatedTickers": ["MAT"]},
            {"title": "Mastercard signs a deal", "providerPublishTime": 1795999999},
            {"title": "Visa jumps on earnings", "providerPublishTime": 1795999999, "relatedTickers": ["V", "MA"]},
        ]
        yf = MagicMock()
        yf.Search.return_value.news = stories
        yf.Search.return_value.quotes = [{"symbol": "MA", "longname": "Mastercard Incorporated"}]
        with patch.dict(sys.modules, {"yfinance": yf}):
            got = ndw._yf_headline_fetcher("MA")
        self.assertEqual([h["title"] for h in got], ["What Mastercard (MA) Doubters Overlooked", "Mastercard signs a deal"])
        self.assertEqual(got[0]["company"], "Mastercard Incorporated")
        self.assertIsNotNone(got[0]["published"].tzinfo)


    def test_headline_must_name_the_company(self):
        cases = [
            ("Axon Is Down 21.8% in 2026 While Motorola Gained 49.3%.", "MSI", "Motorola Solutions, Inc.", True),
            ("Ondas Soars 10% and Confirms Army Contract", "UMAC", "Unusual Machines, Inc.", False),
            ("Dominion or Bank of America: Only One Gets My Money", "BAC", "Bank of America Corporation", True),
            ("Regional bank stocks slide", "BAC", "Bank of America Corporation", False),
            ("Apple, Google and Meta cash flow", "GOOG", "Alphabet Inc.", True),
            ("AT&T or Verizon?", "T", "AT&T Inc.", True),
            ("Net Worth Floridians", "NET", "Cloudflare, Inc.", False),
            ("Why Ford Motor (F) Outpaced the Market", "F", "Ford Motor Company", True),
            ("Berkshire Hathaway (BRK-B) Keeps Cash", "BRK-B", "", True),
            ("How Many Shares of Cummins or A. O. Smith Pay $1,000?", "AOS", "A.O. Smith Corporation", True),
        ]
        for title, sym, company, expected in cases:
            self.assertIs(ndw.names_company(title, sym, company), expected, (sym, title))

    def test_model_is_told_which_company_to_write_about(self):
        dig = _FakeDigester()
        fetch = lambda s: [{**h, "company": f"{s} <b>Corp"} for h in _headline_fetcher(s)]  # noqa: E731
        _run(llm_digester=dig, headline_fetcher=fetch)
        system, user = dig.calls[0][0]
        self.assertIn("never credit it with another company's", system["content"])
        self.assertIn("Company: NVDA", user["content"])


class TestPipeline(unittest.TestCase):
    def test_stage_a_and_b_end_to_end(self):
        dig = _FakeDigester()
        out = _run(llm_digester=dig, inputs=_inputs(n_universe=30, max_llm_tickers=5))
        validated = colab_calibration.validate_news_digest_artifact(out)  # worker output passes the gate
        t = validated["tickers"]
        self.assertNotIn("QUIET", t)  # no headlines -> omitted
        self.assertEqual(t["NVDA"]["headline_count"], 1)  # 200h-old headline outside 48h lookback
        self.assertGreater(t["NVDA"]["finbert_sentiment"], 0.5)
        self.assertTrue(t["NVDA"]["llm_reviewed"])
        self.assertEqual(t["NVDA"]["one_line_summary"], "NVDA digest")
        self.assertEqual(validated["model_used"], "google/gemma-4-26b-a4b-it+ProsusAI/finbert")
        self.assertGreaterEqual(validated["universe_size"], 30)
        # Stage A only rows carry no LLM fields
        stage_a_only = [s for s, e in t.items() if "llm_reviewed" not in e]
        self.assertTrue(stage_a_only)
        # Earnings release snippet reached the NVDA prompt as delimited untrusted data
        nvda_msgs = next(m for b in dig.calls for m in b if "Ticker: NVDA" in m[1]["content"])
        self.assertIn("<release>Revenue rose 40%", nvda_msgs[1]["content"])
        self.assertIn("untrusted", nvda_msgs[0]["content"])

    def test_stage_b_selection_priority_then_earnings_then_movers(self):
        headlines = {"NVDA": [{"title": "x"}], "AAA": [{"title": "AAA Q3 earnings results"}], "BBB": [{"title": "b"}], "CCC": [{"title": "c"}]}
        stage_a = {"NVDA": {"finbert_sentiment": 0.0, "headline_count": 1},
                   "AAA": {"finbert_sentiment": 0.1, "headline_count": 1},
                   "BBB": {"finbert_sentiment": -0.9, "headline_count": 5},
                   "CCC": {"finbert_sentiment": 0.2, "headline_count": 1}}
        self.assertEqual(ndw.select_stage_b(stage_a, headlines, ["NVDA", "MISSING"], 3), ["NVDA", "AAA", "BBB"])

    def test_max_llm_tickers_respected(self):
        dig = _FakeDigester()
        out = _run(llm_digester=dig, inputs=_inputs(n_universe=60, max_llm_tickers=10))
        reviewed = [s for s, e in out["tickers"].items() if e.get("llm_reviewed")]
        self.assertEqual(len(reviewed), 10)
        self.assertIn("NVDA", reviewed)
        self.assertIn("PLTR", reviewed)

    def test_time_budget_truncates_llm_stage(self):
        clock = _Clock()
        dig = _FakeDigester(clock=clock, step=200.0)  # each 8-ticker batch "takes" 200s
        out = _run(llm_digester=dig, clock=clock, inputs=_inputs(n_universe=60, max_llm_tickers=40))
        reviewed = [s for s, e in out["tickers"].items() if e.get("llm_reviewed")]
        self.assertEqual(len(dig.calls), 2)  # 0s ok, 200s ok, 400s > 360s budget -> stop
        self.assertEqual(len(reviewed), 16)
        self.assertIn("time budget", out["notes"])
        fallback = [s for s, e in out["tickers"].items() if e.get("llm_reviewed") is False]
        self.assertEqual(len(fallback), 40 - 16)
        colab_calibration.validate_news_digest_artifact(out)

    def test_finbert_fallback_when_no_gpu_llm(self):
        class _NoGpu:
            model_id = None
            available = False

            def __call__(self, batch):
                raise AssertionError("must not be called")

        out = _run(llm_digester=_NoGpu())
        self.assertEqual(out["model_used"], "ProsusAI/finbert (fallback)")
        nvda = out["tickers"]["NVDA"]
        self.assertFalse(nvda["llm_reviewed"])
        self.assertEqual(nvda["one_line_summary"], "NVIDIA beats Q3 earnings estimates, raises guidance")
        self.assertEqual(nvda["sentiment_score"], nvda["finbert_sentiment"])
        self.assertEqual(nvda["catalyst_type"], "earnings")
        self.assertEqual(nvda["earnings_call_tone"], "n/a")
        self.assertIn("FinBERT fallback", out["notes"])
        colab_calibration.validate_news_digest_artifact(out)

    def test_gpu_model_candidates(self):
        self.assertEqual(ndw.model_candidates_for_gpu("google/gemma-4-26b-a4b-it", 24.0)[0], "google/gemma-4-26b-a4b-it")
        t4 = ndw.model_candidates_for_gpu("google/gemma-4-26b-a4b-it", 15.0)
        self.assertNotIn("google/gemma-4-26b-a4b-it", t4)
        self.assertEqual(t4[0], "google/gemma-4-e4b-it")
        self.assertEqual(ndw.model_candidates_for_gpu("google/gemma-4-26b-a4b-it", 0.0), [])
        self.assertEqual(ndw.parse_job_inputs({"options": {"llm_model_id": "evil/model"}})["llm_model_id"], "google/gemma-4-26b-a4b-it")

    def test_parse_digest_reply_strict(self):
        good = ndw.parse_digest_reply('x {"summary":"Beat and raise.","sentiment":3,"catalyst_type":"weird","earnings_call_tone":"ecstatic"} y')
        self.assertEqual(good["sentiment_score"], 1.0)
        self.assertEqual(good["catalyst_type"], "none")
        self.assertEqual(good["earnings_call_tone"], "n/a")
        self.assertIsNone(ndw.parse_digest_reply('{"summary":"","sentiment":0.1}'))
        self.assertIsNone(ndw.parse_digest_reply('{"summary":"ok","sentiment":"high"}'))
        self.assertIsNone(ndw.parse_digest_reply("no json"))

    def test_yfinance_news_shapes(self):
        legacy = ndw._parse_yf_news_item({
            "title": "Old shape",
            "providerPublishTime": 1795999999,
            "link": "https://finance.yahoo.com/news/old-shape.html",
            "publisher": "Reuters",
        })
        nested = ndw._parse_yf_news_item({
            "content": {
                "title": "New shape",
                "summary": "<b>s</b>",
                "pubDate": "2026-11-24T10:00:00Z",
                "canonicalUrl": {"url": "https://finance.yahoo.com/news/new-shape.html"},
                "provider": {"displayName": "Bloomberg"},
            }
        })
        evil = ndw._parse_yf_news_item({
            "title": "Bad link",
            "link": "javascript:alert(1)",
        })
        self.assertEqual(legacy["title"], "Old shape")
        self.assertEqual(legacy["url"], "https://finance.yahoo.com/news/old-shape.html")
        self.assertEqual(legacy["publisher"], "Reuters")
        self.assertIsNotNone(legacy["published"])
        self.assertEqual(nested["summary"], "s")
        self.assertEqual(nested["url"], "https://finance.yahoo.com/news/new-shape.html")
        self.assertEqual(nested["publisher"], "Bloomberg")
        self.assertEqual(evil["url"], "")
        self.assertIsNone(ndw._parse_yf_news_item({"content": {"title": ""}}))

    def test_pipeline_persists_article_and_sec_links(self):
        dig = _FakeDigester()
        fresh = NOW - timedelta(hours=2)

        def fetch(sym):
            return [
                {
                    "title": f"{sym} beats expectations",
                    "summary": "",
                    "published": fresh,
                    "url": f"https://finance.yahoo.com/news/{sym.lower()}-1.html",
                    "publisher": "Reuters",
                },
                {
                    "title": f"{sym} duplicate url ignored",
                    "summary": "",
                    "published": fresh,
                    "url": f"https://finance.yahoo.com/news/{sym.lower()}-1.html",
                    "publisher": "Reuters",
                },
                {
                    "title": f"{sym} bad scheme dropped",
                    "summary": "",
                    "published": fresh,
                    "url": "javascript:alert(1)",
                    "publisher": "Bad",
                },
            ]

        def sec_fetch(sym):
            if sym == "NVDA":
                return {
                    "text": "Revenue rose 40% year over year.",
                    "url": "https://www.sec.gov/Archives/edgar/data/1045810/0001/ex99-1.htm",
                    "title": "NVDA Form 8-K Earnings Release (Ex-99.1)",
                    "publisher": "SEC EDGAR",
                    "published_at_utc": "2026-11-24T00:00:00Z",
                }
            return None

        out = _run(llm_digester=dig, headline_fetcher=fetch, sec_snippet_fetcher=sec_fetch)
        validated = colab_calibration.validate_news_digest_artifact(out)
        nvda_articles = validated["tickers"]["NVDA"]["articles"]
        self.assertEqual(len(nvda_articles), 2)
        self.assertEqual(nvda_articles[0]["publisher"], "SEC EDGAR")
        self.assertIn("sec.gov/Archives/edgar", nvda_articles[0]["url"])
        self.assertEqual(nvda_articles[1]["url"], "https://finance.yahoo.com/news/nvda-1.html")
        self.assertEqual(nvda_articles[1]["publisher"], "Reuters")
        self.assertEqual(nvda_articles[1]["published_at_utc"], "2026-11-24T13:00:00Z")


class TestValidator(unittest.TestCase):
    def test_accepts_and_sanitizes(self):
        art = _valid_artifact()
        art["tickers"]["NVDA"]["one_line_summary"] = "NVIDIA\x00 beat\n\n estimates " + "x" * 200
        out = colab_calibration.validate_news_digest_artifact(art)
        summary = out["tickers"]["NVDA"]["one_line_summary"]
        self.assertLessEqual(len(summary), 160)
        self.assertNotIn("\x00", summary)
        self.assertNotIn("\n", summary)

    def _assert_rejects(self, mutate):
        art = _valid_artifact()
        mutate(art)
        with self.assertRaises(ValueError):
            colab_calibration.validate_news_digest_artifact(art)

    def test_rejects_bad_sentiment(self):
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(sentiment_score=1.5))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(finbert_sentiment=float("nan")))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(sentiment_score=True))

    def test_rejects_oversized_strings(self):
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(one_line_summary="x" * 5000))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(top_headline="y" * 401))

    def test_rejects_unknown_keys_and_bad_enums(self):
        self._assert_rejects(lambda a: a.update(portfolio_value_eur=1))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(shares=10))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(catalyst_type="moonshot"))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(earnings_call_tone="ecstatic"))
        self._assert_rejects(lambda a: a["tickers"].update({"bad ticker!": {"finbert_sentiment": 0, "headline_count": 0}}))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].pop("headline_count"))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(headline_count=True))
        self._assert_rejects(lambda a: a.update(schema_version="1.0"))

    def test_validates_and_rejects_bad_articles(self):
        art = _valid_artifact()
        art["tickers"]["NVDA"]["articles"] = [
            {
                "title": "NVIDIA beats estimates",
                "url": "https://finance.yahoo.com/news/nvda.html",
                "publisher": "Reuters",
                "published_at_utc": "2026-11-24T14:00:00Z",
            },
            {
                "title": "NVIDIA beats estimates duplicate URL",
                "url": "https://finance.yahoo.com/news/nvda.html",
            },
        ]
        out = colab_calibration.validate_news_digest_artifact(art)
        self.assertEqual(len(out["tickers"]["NVDA"]["articles"]), 1)

        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(
            articles=[{"title": "Bad", "url": "javascript:alert(1)"}]
        ))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(
            articles=[{"title": "Bad", "url": "data:text/html,hi"}]
        ))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(
            articles=[{"title": "Bad", "url": "https://example.com/a", "extra": 1}]
        ))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(
            articles=[{"title": "Bad", "url": "https://example.com/a", "published_at_utc": "not-a-date"}]
        ))
        self._assert_rejects(lambda a: a["tickers"]["NVDA"].update(
            articles=[{"title": f"A{i}", "url": f"https://example.com/{i}"} for i in range(9)]
        ))

    def test_registry_and_import_roundtrip(self):
        self.assertEqual(colab_calibration.ARTIFACT_REGISTRY["news_digest"], ("colab_news_digest.json", 24.0))
        td = tempfile.mkdtemp()
        try:
            summary = colab_calibration.import_colab_artifact("news_digest", _valid_artifact(), cache_dir=td)
            self.assertEqual(summary["item_count"], 4)
            self.assertTrue(os.path.exists(os.path.join(td, "colab_news_digest.json")))
            st = colab_calibration.get_artifact_status("news_digest", cache_dir=td)
            self.assertTrue(st["loaded"])
            self.assertEqual(st["freshness"]["ttl_hours"], 24.0)
        finally:
            shutil.rmtree(td, ignore_errors=True)


class _Svc:
    def get_portfolio_basket(self):
        return {"portfolio": [{"ticker": "NVDA", "shares": 12, "wac": 7777.0}], "unallocated_cash_eur": 2359.8}

    def get_watchlist(self):
        return ["PLTR"]

    def get_decision_log(self):
        return []

    def get_ssot_data(self):
        return {}


class TestJobsAndEgress(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        colab_calibration.import_colab_artifact("quant_scout", {
            "schema_version": "2.0", "generated_at_utc": "2026-11-24T15:00:00Z", "universe_size": 500,
            "candidates": [{"ticker": "RKLB", "composite_score": 10, "rs_3m_pct": 5, "corr_to_portfolio": 0.1,
                            "vol_regime": "NORMAL", "cluster_label": "Momentum"}],
        }, cache_dir=self.td)

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def test_job_spec_l4_and_not_in_startup_pipeline(self):
        spec = colab_jobs.JOB_SPEC["news_digest"]
        self.assertEqual(spec["default_accelerator"], "L4")
        self.assertEqual(spec["worker_filename"], "news_digest_worker.py")
        self.assertEqual(spec["label"], "News & Earnings Digest (500+)")
        self.assertNotIn("news_digest", colab_jobs.STARTUP_PIPELINE_ORDER)
        src = colab_jobs._default_worker_loader("news_digest")
        self.assertIn("<<<GEM_COLAB_JSON_START>>>", src)
        self.assertIn("GEM_JOB_INPUTS", src)

    def test_zero_secret_job_inputs(self):
        mgr = colab_jobs.ColabJobManager(cache_dir=self.td, service_provider=lambda: _Svc(),
                                         config_loader=lambda: colab_mcp_client.ColabMCPConfig(mode="stdio"),
                                         client_factory=lambda cfg: MagicMock())
        inputs = mgr._build_job_inputs("news_digest", {"max_llm_tickers": 40}, None)
        blob = json.dumps(inputs)
        self.assertEqual(inputs["priority_symbols"], ["NVDA", "PLTR"])
        self.assertEqual(inputs["symbols"][:3], ["NVDA", "PLTR", "RKLB"])
        self.assertNotIn("portfolio_weights_pct", inputs)
        for forbidden in ("7777", "2359", "shares", "wac", "unallocated"):
            self.assertNotIn(forbidden, blob)
        with self.assertRaises(ValueError):
            colab_mcp_client.sanitize_job_inputs({**inputs, "shares": {"NVDA": 12}})

    def _mgr(self, svc):
        return colab_jobs.ColabJobManager(cache_dir=self.td, service_provider=lambda: svc,
                                          config_loader=lambda: colab_mcp_client.ColabMCPConfig(mode="stdio"),
                                          client_factory=lambda cfg: MagicMock())

    def test_t4_is_used_only_when_no_l4_is_free(self):
        no_l4 = ("Colab CLI execution failed: ColabRequestError: Failed to issue request POST \n"
                 "https://colab.research.google.com/tun/m/assign?nbh=x&variant=GPU&accelerator=L4: Service \nUnavailable")
        for error, machines, status in ((no_l4, ["L4", "T4"], "succeeded"), ("worker crashed", ["L4"], "failed")):
            used = []

            class _Client:
                def execute_python_script_sync(self, _src, _inputs, accelerator="CPU"):
                    used.append(accelerator)
                    if accelerator == "L4":
                        raise RuntimeError(error)
                    return _valid_artifact()

            mgr = colab_jobs.ColabJobManager(cache_dir=self.td, service_provider=lambda: _Svc(),
                                             config_loader=lambda: colab_mcp_client.ColabMCPConfig(mode="stdio"),
                                             client_factory=lambda cfg: _Client(), worker_loader=lambda _jt: "print(1)")
            job_id = mgr.submit_job("news_digest")["job_id"]
            deadline = time.monotonic() + 10
            while mgr.get_job(job_id)["status"] not in {"succeeded", "failed"} and time.monotonic() < deadline:
                time.sleep(0.02)
            job = mgr.get_job(job_id)
            self.assertEqual((used, job["status"], job["accelerator"]), (machines, status, machines[-1]))

    def _stale_bundle(self, service=None, live_prices=None):
        # Bundle symbols as export_colab_bundle builds them: holdings, watchlist, then every
        # daily-history cache symbol (stale tickers, reference ETFs, ^ indices).
        return {"symbols": ["NVDA", "PLTR", "GOOG", "AMZN", "UUP", "^VIX"], "portfolio_weights_pct": {"NVDA": 100.0}}

    def test_sec_nlp_inputs_only_held_and_watched(self):
        with patch.object(colab_jobs, "export_colab_bundle", side_effect=self._stale_bundle):
            inputs = self._mgr(_Svc())._build_job_inputs("sec_nlp", {}, None)
        self.assertEqual(inputs["symbols"], ["NVDA", "PLTR"])
        # Ticker strings only: no holding weights, shares, cash or WAC leave the machine.
        self.assertNotIn("portfolio_weights_pct", inputs)
        blob = json.dumps(inputs)
        for forbidden in ("7777", "2359", "shares", "wac", "unallocated", "weights"):
            self.assertNotIn(forbidden, blob)

    def test_sec_nlp_explicit_tickers_win(self):
        with patch.object(colab_jobs, "export_colab_bundle", side_effect=self._stale_bundle):
            inputs = self._mgr(_Svc())._build_job_inputs("sec_nlp", {"tickers": ["TSLA"]}, None)
        self.assertEqual(inputs["symbols"], ["TSLA"])

    def test_sec_nlp_fails_closed_without_stale_fallback(self):
        class _Broken(_Svc):
            def get_watchlist(self):
                raise RuntimeError("persistence unavailable")

        with patch.object(colab_jobs, "export_colab_bundle", side_effect=self._stale_bundle):
            inputs = self._mgr(_Broken())._build_job_inputs("sec_nlp", {}, None)
        self.assertEqual(inputs["symbols"], [])

    def test_other_jobs_keep_full_bundle_symbols(self):
        with patch.object(colab_jobs, "export_colab_bundle", side_effect=self._stale_bundle):
            inputs = self._mgr(_Svc())._build_job_inputs("vol_surface", {}, None)
        self.assertEqual(inputs["symbols"], ["NVDA", "PLTR", "GOOG", "AMZN", "UUP", "^VIX"])

    def test_quant_scout_keeps_portfolio_weights(self):
        # Stock Finder's portfolio-correlation score needs the weights; only sec_nlp/news_digest drop them.
        with patch.object(colab_jobs, "export_colab_bundle", side_effect=self._stale_bundle):
            inputs = self._mgr(_Svc())._build_job_inputs("quant_scout", {}, None)
        self.assertEqual(inputs["portfolio_weights_pct"], {"NVDA": 100.0})

    def test_option_validation(self):
        ok = colab_jobs._sanitize_options({"max_llm_tickers": 60, "lookback_hours": 48, "universe_size": 550,
                                           "llm_model_id": "google/gemma-4-e4b-it"})
        self.assertEqual(ok["llm_model_id"], "google/gemma-4-e4b-it")
        for bad in ({"llm_model_id": "attacker/model"}, {"max_llm_tickers": 0}, {"max_llm_tickers": 500},
                    {"lookback_hours": True}, {"universe_size": 5000}):
            with self.assertRaises(ValueError):
                colab_jobs._sanitize_options(bad)


class TestCouncilProjection(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp()
        art = _valid_artifact(n=600)
        for i in range(30):
            art["tickers"][f"T{i:03d}"].update(one_line_summary=f"mover {i}", sentiment_score=-0.9 + i * 0.01,
                                               catalyst_type="analyst", earnings_call_tone="n/a", llm_reviewed=True)
        art["tickers"]["PLTR"] = {"finbert_sentiment": -0.3, "headline_count": 3, "top_headline": "PLTR wins contract"}
        colab_calibration.import_colab_artifact("news_digest", art, cache_dir=self.td)
        self.path = os.path.join(self.td, "colab_news_digest.json")

    def tearDown(self):
        shutil.rmtree(self.td, ignore_errors=True)

    def test_read_colab_quant_signals_compact_read_only(self):
        import tools

        before = _snap(self.path)
        with patch.object(tools, "get_persistence_service", return_value=_Svc()):
            res = json.loads(tools.read_colab_quant_signals("news_digest", cache_dir=self.td))
        nd = res["artifacts"]["news_digest"]["data"]
        self.assertEqual(nd["tickers_total"], 602)
        self.assertLessEqual(len(nd["tickers"]), tools.NEWS_DIGEST_COUNCIL_MAX)
        self.assertEqual(list(nd["tickers"])[:2], ["NVDA", "PLTR"])  # held, then watchlist
        self.assertEqual(nd["tickers"]["PLTR"]["one_line_summary"], "PLTR wins contract")  # Stage-A fallback text
        self.assertEqual(nd["tickers"]["PLTR"]["sentiment_score"], -0.3)
        self.assertTrue(any(t.startswith("T0") for t in nd["tickers"]))  # strongest LLM movers appended
        self.assertNotIn("7777", json.dumps(res))

        with patch.object(tools, "get_persistence_service", return_value=_Svc()):
            one = json.loads(tools.read_colab_quant_signals("news_digest", ticker="nvda", cache_dir=self.td))
        self.assertEqual(list(one["artifacts"]["news_digest"]["data"]["tickers"]), ["NVDA"])

        with patch.object(tools, "get_persistence_service", return_value=_Svc()):
            allres = json.loads(tools.read_colab_quant_signals("all", cache_dir=self.td))
        self.assertIn("news_digest", allres["artifacts"])
        self.assertLess(len(json.dumps(allres["artifacts"]["news_digest"])), 12_000)

        after = _snap(self.path)
        self.assertEqual(before, after)


class TestNewsSourcesEndpoint(unittest.TestCase):
    def test_sources_endpoint_prefers_cached_digest_then_live_fallback(self):
        import asyncio
        import web_server

        with web_server._NEWS_SOURCES_CACHE_LOCK:
            web_server._NEWS_SOURCES_CACHE.clear()

        cached_art = _valid_artifact()
        cached_art["tickers"]["NVDA"]["articles"] = [
            {
                "title": "NVDA saved link",
                "url": "https://finance.yahoo.com/news/nvda-saved.html",
                "publisher": "Reuters",
                "published_at_utc": "2026-11-24T14:00:00Z",
            }
        ]
        live_calls = []

        def fake_live(sym):
            live_calls.append(sym)
            return [
                {
                    "title": f"{sym} live story",
                    "url": f"https://finance.yahoo.com/news/{sym.lower()}-live.html",
                    "publisher": "Yahoo Finance",
                    "published": NOW,
                }
            ]

        with patch.object(web_server, "load_colab_artifact", return_value=cached_art), \
                patch.object(web_server, "_fetch_yf_news_headlines", side_effect=fake_live):
            saved_resp = asyncio.run(web_server.get_news_digest_ticker_sources_endpoint("nvda"))
            self.assertEqual(saved_resp["source"], "news_digest")
            self.assertEqual(saved_resp["articles"][0]["url"], "https://finance.yahoo.com/news/nvda-saved.html")
            self.assertEqual(live_calls, [])

            live_resp = asyncio.run(web_server.get_news_digest_ticker_sources_endpoint("T000"))
            self.assertEqual(live_resp["source"], "live_headlines")
            self.assertEqual(live_resp["articles"][0]["url"], "https://finance.yahoo.com/news/t000-live.html")
            self.assertEqual(live_calls, ["T000"])

            # Second call hits TTL cache instead of re-querying Yahoo Finance.
            cached_live_resp = asyncio.run(web_server.get_news_digest_ticker_sources_endpoint("T000"))
            self.assertEqual(cached_live_resp["source"], "live_headlines")
            self.assertEqual(live_calls, ["T000"])

            bad_resp = asyncio.run(web_server.get_news_digest_ticker_sources_endpoint("bad ticker!"))
            self.assertEqual(bad_resp.status_code, 422)

        with web_server._NEWS_SOURCES_CACHE_LOCK:
            web_server._NEWS_SOURCES_CACHE.clear()
        with patch.object(web_server, "load_colab_artifact", return_value=None), \
                patch.object(web_server, "_fetch_yf_news_headlines", side_effect=OSError("offline")):
            offline_resp = asyncio.run(web_server.get_news_digest_ticker_sources_endpoint("AMD"))
            self.assertEqual(offline_resp["source"], "unavailable")
            self.assertEqual(offline_resp["articles"], [])


if __name__ == "__main__":
    unittest.main()
