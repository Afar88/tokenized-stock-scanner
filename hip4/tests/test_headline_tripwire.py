"""Offline paper runs with fake market data and mocked RSS / Gemini HTTP responses."""
import io
import json
import os
import secrets
import sqlite3
import sys
import tempfile
import unittest
from email.utils import formatdate
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
import headline_tripwire as ht  # noqa: E402
import mm_core as mc  # noqa: E402
import paper_mm as pm  # noqa: E402
from test_hip4_mm import FakeFeed, MultiMarketFeed, T0, recurring  # noqa: E402

TITLE = "Solana validators halt the network"
LINK = "https://example.org/solana"
FLAG = dict(market_moving=True, is_recap_or_commentary=False, asset="SOL", direction="down", confidence=0.9,
            reason="Network halted")


def rss(*items):
    rows = "".join(f"<item><title>{escape(title)}</title><link>{escape(link)}</link>"
                   f"<pubDate>{formatdate(ts, usegmt=True)}</pubDate></item>" for title, link, ts in items)
    return f"<rss><channel>{rows}</channel></rss>".encode()


class HeadlineTripwire(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.feed = FakeFeed()
        self.feed.outcomes = [recurring()]
        self.cfg = dict(mc.DEFAULT_CONFIG)
        self.google = rss((TITLE, LINK, T0))
        self.coindesk = rss()
        self.verdict = FLAG
        self.gemini, self.feeds = [], []
        self.key = secrets.token_urlsafe()
        env = patch.dict(os.environ, GEMINI_API_KEY=self.key)
        env.start()
        self.addCleanup(env.stop)
        http = patch("urllib.request.urlopen", side_effect=self.urlopen)
        self.http = http.start()
        self.addCleanup(http.stop)

    def urlopen(self, request, timeout):
        if request.full_url == ht.GEMINI:
            self.gemini.append(request)
            data = self.verdict
            if not isinstance(data, Exception):
                text = data if isinstance(data, str) else json.dumps(data)
                data = json.dumps({"candidates": [{"content": {"parts": [{"text": text}]}}]}).encode()
        else:
            self.feeds.append(request)
            data = self.coindesk if request.full_url == ht.COINDESK else self.google
        if isinstance(data, Exception):
            raise data
        return io.BytesIO(data)

    def run_at(self, offset=0):
        self.feed.now = T0 + offset
        return pm.run(self.path, self.cfg, feed=self.feed, now=self.feed.now, log=lambda *_: None)

    def events(self, kind):
        rows = (self.path / "events.jsonl").read_text().splitlines()
        return [e for e in map(json.loads, rows) if e["kind"] == kind]

    def rows(self, sql):
        db = sqlite3.connect(self.path / "hip4_paper.sqlite")
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def test_trade_during_classification_cannot_fill_a_new_quote(self):
        self.verdict = dict(FLAG, market_moving=False)
        with patch.object(pm.time, "time", side_effect=lambda: T0 + (10 if self.gemini else 0)):
            result = pm.run(self.path, self.cfg, feed=self.feed, log=lambda *_: None)
        bid = next(q for q in result["quotes"] if q["side"] == "bid")
        self.feed.trade_rows["#909050"] = [dict(px=str(bid["px"] - 0.01), sz="2", time=int((T0 + 5)*1000), tid=7)]
        self.assertEqual(self.run_at(600)["fills"], 0)
        self.assertEqual(self.rows("SELECT DISTINCT placed_ms FROM orders WHERE run_id=1"), [((T0 + 10)*1000,)])

    def test_freshness_at_feed_read_and_full_pause_from_verdict(self):
        self.google = rss((TITLE, LINK, T0 + 2))

        def clock():
            return T0 + (12 if self.gemini else 4 if self.feeds else 0)

        with patch.object(pm.time, "time", side_effect=clock):
            result = pm.run(self.path, self.cfg, feed=self.feed, log=lambda *_: None)
        self.assertFalse(result["quotes"])
        event, = self.events("headline_pause")
        self.assertEqual(event["ts"], T0 + 12)
        self.assertEqual(event["until"], "2026-12-28T23:00:12+00:00")
        self.assertFalse(self.run_at(3601)["quotes"])
        self.assertEqual(len(self.run_at(3612)["quotes"]), 2)

    def test_flag_pulls_openings_persists_and_expires(self):
        self.google = rss()
        self.assertEqual(len(self.run_at()["quotes"]), 2)
        self.google = rss((TITLE, LINK, T0 + 300))
        result = self.run_at(600)
        self.assertEqual(result["quotes"], [])
        self.assertEqual(result["skips"]["headline tripwire"], 1)
        self.assertEqual(self.rows("SELECT status FROM orders"), [("cancelled",), ("cancelled",)])
        event, = self.events("headline_pause")
        self.assertEqual((event["underlying"], event["headline"], event["reason"]), ("SOL", TITLE, FLAG["reason"]))
        self.assertNotIn("outcome", event)
        self.assertEqual(event["until"], "2026-12-28T23:10:00+00:00")
        report = (self.path / "reports/latest.md").read_text()
        for text in ("headline tripwire", TITLE, FLAG["reason"], "23:10 UTC"):
            self.assertIn(text, report)
            self.assertIn(text, self.rows("SELECT reason FROM skips WHERE outcome=90905")[0][0])
        self.assertFalse(self.run_at(1200)["quotes"])
        self.assertEqual(len(self.gemini), 1)
        self.assertEqual(len(self.run_at(4200)["quotes"]), 2)

    def test_closing_quote_allowed_after_fill_but_topup_blocked(self):
        self.google = rss()
        bid = next(q for q in self.run_at()["quotes"] if q["side"] == "bid")
        self.feed.trade_rows["#909050"] = [dict(px=str(bid["px"] - 0.01), sz="2", time=int((T0 + 300)*1000), tid=7)]
        self.google = rss((TITLE, LINK, T0 + 300))
        result = self.run_at(600)
        self.assertEqual(result["fills"], 1)
        self.assertEqual([q["purpose"] for q in result["quotes"]], ["reduce"])
        self.assertIn("headline tripwire", result["skips"])
        self.cfg.update(allow_topup=True, sell_min_usd=3)
        self.assertFalse(self.run_at(1200)["quotes"])
        self.cfg.update(headline_tripwire_enabled=False)
        self.assertEqual([q["purpose"] for q in self.run_at(1800)["quotes"]], ["topup"])

    def test_unflagged_and_configurable_threshold(self):
        self.verdict = dict(FLAG, market_moving=False, confidence=1)
        self.assertEqual(len(self.run_at()["quotes"]), 2)
        self.cfg.update(headline_min_confidence=0.8, headline_pause_min=5)
        self.verdict = dict(FLAG, confidence=0.79)
        self.google = rss((TITLE, LINK + "/2", T0 + 1))
        self.assertEqual(len(self.run_at(600)["quotes"]), 2)
        self.verdict = dict(FLAG, confidence=0.8)
        self.google = rss((TITLE, LINK + "/3", T0 + 601))
        self.assertFalse(self.run_at(1200)["quotes"])
        self.assertEqual(len(self.run_at(1500)["quotes"]), 2)

    def test_dedupe_across_feeds_runs_and_strikes(self):
        self.feed.outcomes.append(recurring(90906))
        self.feed.vol["#909060"] = 600
        self.feed.book["#909060"] = self.feed.book["#909050"]
        self.coindesk = self.google
        self.assertEqual(self.run_at()["skips"]["headline tripwire"], 2)
        self.assertEqual(self.run_at(600)["skips"]["headline tripwire"], 2)
        self.assertEqual(len(self.feeds), 4)
        self.assertEqual(len(self.gemini), 1)
        self.assertEqual(self.rows("SELECT link FROM headline_seen"), [(LINK,)])

    def test_shared_link_gets_one_call_but_separate_asset_verdicts(self):
        self.feed = MultiMarketFeed()
        self.google = self.coindesk = rss(("Solana stablecoin moves to Ethereum", LINK, T0))
        self.verdict = [dict(FLAG, market_moving=False), dict(FLAG, asset="ETH", direction="up")]
        for offset in (0, 600):
            run = self.run_at(offset)
            self.assertIn(90905, run["markets"])
            self.assertNotIn(90902, run["markets"])
            self.assertEqual(run["skips"]["headline tripwire"], 1)
        request, = self.gemini
        schema = json.loads(request.data)["generationConfig"]["responseJsonSchema"]
        self.assertEqual(schema["items"]["properties"]["asset"]["enum"], ["ETH", "SOL"])
        self.assertEqual(self.rows("SELECT link FROM headline_seen"), [(LINK,)])

    def test_later_feed_can_pull_earlier_asset_before_placement(self):
        self.feed = MultiMarketFeed()
        self.google = rss()
        self.cfg["max_markets"] = 1
        self.run_at()
        self.cfg["max_markets"] = 3
        self.verdict = [FLAG, dict(FLAG, asset="ETH", market_moving=False)]

        def eth_only(request, timeout):
            if "Ethereum" in request.full_url:
                return io.BytesIO(rss(("Ethereum gains as Solana halts", LINK, T0 + 5)))
            return self.urlopen(request, timeout)

        self.http.side_effect = eth_only
        result = self.run_at(600)
        self.assertIn(90902, result["markets"])
        self.assertNotIn(90905, result["markets"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM orders WHERE outcome=90905 AND status='open'"), [(0,)])
        self.assertEqual(len(self.gemini), 1)

    def test_missing_or_duplicate_asset_in_batch_fails_open(self):
        self.feed = MultiMarketFeed()
        for i, response in enumerate(([FLAG], [FLAG, FLAG])):
            self.google = rss(("SOL and ETH news", LINK + str(i), T0))
            self.verdict = response
            self.assertEqual(self.run_at(i)["markets"], [90905, 90902, 90903])
        self.assertEqual(len(self.events("headline_error")), 2)

    def test_recent_matching_rss_only_and_request_format(self):
        self.google = rss((TITLE, LINK + "/old", T0 - 3601), (TITLE, LINK + "/future", T0 + 1))
        self.coindesk = rss(("Consolidation of Bitcoin miners", LINK + "/other", T0), (TITLE, LINK, T0 - 2700))
        self.assertFalse(self.run_at()["quotes"])
        query = parse_qs(urlsplit(self.feeds[0].full_url).query)["q"][0]
        for term in ("Solana", "SOL", "when:1h"):
            self.assertIn(term, query)
        for call in self.http.call_args_list:
            self.assertEqual(call.kwargs["timeout"], 10)
        for request in self.feeds:
            self.assertNotIn(self.key, str(request.header_items()))
        req, = self.gemini
        self.assertNotIn(self.key, req.full_url + req.data.decode())
        self.assertTrue(req.get_header("X-goog-api-key") == self.key)
        config = json.loads(req.data)["generationConfig"]
        self.assertEqual(config["responseMimeType"], "application/json")
        self.assertEqual(set(config["responseJsonSchema"]["required"]), set(FLAG))
        self.assertEqual(self.rows("SELECT link FROM headline_seen"), [(LINK,)])

    def test_only_quoted_markets_and_eligible_replacements(self):
        self.feed = MultiMarketFeed()
        self.cfg.update(rules_enabled=False, max_markets=3)     # 4 eligible markets, 3 slots: NVDA is the replacement
        self.google = rss()
        self.assertEqual(self.run_at()["markets"], [90905, 90902, 90903])
        self.assertEqual(len(self.feeds), 4)  # three searches and one shared CoinDesk fetch
        self.feeds.clear()
        self.google = rss((TITLE, LINK, T0 + 10))
        self.assertEqual(self.run_at(600)["markets"], [90902, 90903, 87795])
        self.assertEqual(len(self.feeds), 5)
        self.assertIn("NVDA", self.feeds[-1].full_url)
        self.assertIn("Nvidia", self.feeds[-1].full_url)
        self.assertEqual(len(self.gemini), 1)

    def test_resting_market_checked_even_if_it_loses_eligibility(self):
        self.google = rss()
        self.run_at()
        self.feed.vol.clear()
        self.google = rss((TITLE, LINK, T0 + 1))
        self.assertIn("headline tripwire", self.run_at(600)["skips"])
        self.assertEqual(len(self.gemini), 1)

    def test_bad_json_and_invalid_types_fail_open(self):
        cases = ["not JSON", [], dict(FLAG, confidence=True), dict(FLAG, confidence=1.1),
                 dict(FLAG, market_moving="true"), dict(FLAG, asset="BTC"), dict(FLAG, direction="sideways"),
                 dict(FLAG, unexpected=True), dict(FLAG, reason="")]
        for i, verdict in enumerate(cases):
            with self.subTest(verdict=verdict):
                self.google = rss((TITLE, LINK + str(i), T0))
                self.verdict = verdict
                self.assertEqual(len(self.run_at(i)["quotes"]), 2)
        self.assertEqual(len(self.events("headline_error")), len(cases))

    def test_timeout_and_rate_limit_log_without_secrets_or_retries(self):
        for i, error in enumerate([TimeoutError(self.key), HTTPError(ht.GEMINI, 429, self.key, {}, None)]):
            self.google = rss((TITLE, LINK + str(i), T0 + i), (TITLE, LINK + "/extra", T0 - 50))
            self.verdict = error
            self.assertEqual(len(self.run_at(i)["quotes"]), 2)
        self.assertEqual(len(self.gemini), 2)
        errors = self.events("headline_error")
        self.assertEqual([e["error"] for e in errors], ["TimeoutError", "HTTPError"])
        self.assertEqual(errors[1]["status"], 429)
        self.assertNotIn(self.key, (self.path / "events.jsonl").read_text())
        self.assertNotIn(self.key, (self.path / "reports/latest.md").read_text())

    def test_feed_timeout_and_malformed_xml_keep_paper_run_alive(self):
        self.google, self.coindesk = TimeoutError(), b"<broken>"
        self.assertEqual(len(self.run_at()["quotes"]), 2)
        self.assertEqual([e["source"] for e in self.events("headline_error")], ["Google News", "CoinDesk"])
        self.assertFalse(self.gemini)

    def test_missing_key_or_disabled_is_quiet(self):
        with patch.dict(os.environ, GEMINI_API_KEY=""):
            self.assertEqual(len(self.run_at()["quotes"]), 2)
        self.cfg.update(headline_tripwire_enabled=False)
        self.assertEqual(len(self.run_at(600)["quotes"]), 2)
        self.http.assert_not_called()
        self.assertFalse(self.events("headline_error"))

    def test_global_cap_leaves_unsent_links_for_later(self):
        self.feed = MultiMarketFeed()
        self.cfg.update(headline_max_calls=3)
        self.google = rss(*[(sym + " update", LINK + sym + str(i), T0 - i)
                            for sym in ("SOL", "ETH", "BTC") for i in range(2)])
        def not_moving(key, tickers, title):
            return [dict(FLAG, asset=ticker, market_moving=False) for ticker in tickers]
        with patch.object(ht, "classify", side_effect=not_moving) as classify:
            self.run_at()
            self.assertEqual([c.args[1] for c in classify.call_args_list], [["SOL"], ["ETH"], ["BTC"]])
            self.assertEqual(self.rows("SELECT COUNT(*) FROM headline_seen"), [(3,)])
            self.run_at(600)
            self.assertEqual(classify.call_count, 6)
            self.assertEqual(self.rows("SELECT COUNT(*) FROM headline_seen"), [(6,)])

    # ---- tightened rules: recap/commentary, freshness, one log per pause, per-underlying cap
    def report(self):
        return (self.path / "reports/latest.md").read_text()

    def test_recap_or_commentary_never_flags_and_default_threshold(self):
        self.assertEqual(mc.DEFAULT_CONFIG["headline_min_confidence"], 0.85)
        self.google = rss(("Solana drops below $150 level", LINK, T0))
        self.verdict = dict(FLAG, is_recap_or_commentary=True, confidence=0.99)
        self.assertEqual(len(self.run_at()["quotes"]), 2)
        self.google = rss((TITLE, LINK + "/2", T0 + 600))
        self.verdict = dict(FLAG, confidence=0.84)
        self.assertEqual(len(self.run_at(600)["quotes"]), 2)
        self.assertFalse(self.events("headline_pause"))
        self.assertIn("Headlines:** 1 checked, 0 flagged, pauses active: none", self.report())
        prompt = json.loads(self.gemini[0].data)["contents"][0]["parts"][0]["text"]
        for text in ("NOT market-moving", "price move", "is_recap_or_commentary", "1%", "next hour"):
            self.assertIn(text, prompt)
        schema = json.loads(self.gemini[0].data)["generationConfig"]["responseJsonSchema"]
        self.assertIn("is_recap_or_commentary", schema["required"])
        self.verdict = {k: v for k, v in FLAG.items() if k != "is_recap_or_commentary"}
        self.google = rss((TITLE, LINK + "/3", T0 + 1200))
        self.assertEqual(len(self.run_at(1200)["quotes"]), 2)
        self.assertEqual(len(self.events("headline_error")), 1)

    def test_stale_pubdate_is_seen_but_never_classified(self):
        self.google = rss((TITLE, LINK, T0 - 45 * 60 - 1))
        self.assertEqual(len(self.run_at()["quotes"]), 2)
        self.assertFalse(self.gemini)
        self.assertEqual(self.rows("SELECT link FROM headline_seen"), [(LINK,)])
        self.assertIn("Headlines:** 1 checked, 0 flagged, pauses active: none", self.report())
        self.assertEqual(len(self.run_at(300)["quotes"]), 2)
        self.assertIn("Headlines:** 0 checked", self.report())
        self.assertFalse(self.gemini)

    def test_undated_item_counts_as_checked_once_but_never_pauses(self):
        self.google = f"<rss><channel><item><title>{TITLE}</title><link>{LINK}</link></item></channel></rss>".encode()
        self.assertEqual(len(self.run_at()["quotes"]), 2)
        self.assertIn("Headlines:** 1 checked, 0 flagged", self.report())
        self.assertEqual(len(self.run_at(300)["quotes"]), 2)
        self.assertIn("Headlines:** 0 checked", self.report())
        self.assertFalse(self.gemini)
        self.assertFalse(self.events("headline_pause"))

    def test_one_headline_pause_event_per_pause_across_strikes_and_runs(self):
        self.feed.outcomes.append(recurring(90906))
        self.feed.vol["#909060"] = 600
        self.feed.book["#909060"] = self.feed.book["#909050"]
        for offset in (0, 300, 600, 900):
            self.assertEqual(self.run_at(offset)["skips"]["headline tripwire"], 2)
        event, = self.events("headline_pause")
        self.assertEqual((event["underlying"], event["override"]), ("SOL", False))
        self.assertIn("published", event)
        self.assertRegex(self.report(), r"Headlines:\*\* 0 checked, 0 flagged, pauses active: SOL until \d\d:\d\d UTC")

    def test_cap_one_pause_per_underlying_per_window(self):
        self.assertEqual(mc.DEFAULT_CONFIG["headline_cap_min"], 180)   # 3h by default; shortened here for the market's expiry
        self.cfg.update(headline_pause_min=10, headline_cap_min=60)
        self.run_at()                                               # pause 1 starts at T0, ends T0+600
        for i, offset in enumerate((300, 1200, 3000), 2):           # inside the active pause, then inside the cap
            self.google = rss((TITLE, f"{LINK}/{i}", T0 + offset))
            result = self.run_at(offset)
            self.assertEqual(bool(result["quotes"]), offset > 600)
        self.assertEqual(len(self.gemini), 4)
        self.assertEqual(len(self.events("headline_pause")), 1)
        self.assertIn("1 flagged (1 held back by the 1h cap)", self.report())
        self.google = rss((TITLE, LINK + "/late", T0 + 3600))
        self.assertFalse(self.run_at(3600)["quotes"])                # a full window after the first pause started
        self.assertEqual(len(self.events("headline_pause")), 2)

    def test_high_confidence_flag_overrides_the_cap(self):
        self.cfg.update(headline_pause_min=10, headline_cap_min=60)
        self.run_at()
        self.google = rss((TITLE, LINK + "/2", T0 + 1200))
        self.verdict = dict(FLAG, confidence=0.95)
        self.assertFalse(self.run_at(1200)["quotes"])
        first, second = self.events("headline_pause")
        self.assertEqual((first["override"], second["override"], second["confidence"]), (False, True, 0.95))
        self.assertFalse(self.run_at(1200 + 599)["quotes"])
        self.assertEqual(len(self.run_at(1200 + 601)["quotes"]), 2)
