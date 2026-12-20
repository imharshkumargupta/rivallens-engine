"""Fixture tests for the RivalLens engine. No network: a FakeFetcher
serves local fixture content, so the full run() pipeline is exercised
exactly as GitHub Actions will run it, minus real bank sites."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import checker  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
COMPANY = {"id": "fakebank", "name": "FakeBank", "is_my_company": False}


class TestExtractionAndDiff(unittest.TestCase):
    def test_rate_change_flagged_noise_ignored(self):
        old = checker.extract((FIXTURES / "fake-bank-fd-v1.html").read_text())
        new = checker.extract((FIXTURES / "fake-bank-fd-v2.html").read_text())
        rec = checker.diff_page(
            COMPANY, "FD Rates", "https://example.invalid/fixed-deposit",
            old, new, "priority", checker.now_utc())
        self.assertIsNotNone(rec)
        self.assertEqual(rec["category"], "Rate change")
        self.assertEqual(rec["importance"], "High")
        blob = json.dumps(rec).lower()
        self.assertNotIn("cookie", blob)
        self.assertNotIn("hurry", blob)

    def test_identical_page_no_record(self):
        snap = checker.extract((FIXTURES / "fake-bank-fd-v1.html").read_text())
        rec = checker.diff_page(COMPANY, "FD Rates", "https://x.invalid/",
                                snap, snap, "priority", checker.now_utc())
        self.assertIsNone(rec)


class TestSitemapDiff(unittest.TestCase):
    def test_new_removed_lastmod(self):
        old, _ = checker.parse_sitemap((FIXTURES / "sitemap-v1.xml").read_text())
        new, _ = checker.parse_sitemap((FIXTURES / "sitemap-v2.xml").read_text())
        records, queue = checker.diff_sitemap(
            COMPANY, old, new,
            datetime(2026, 12, 19, tzinfo=timezone.utc))
        cats = {(r["category"], r["page_type"]) for r in records}
        self.assertIn(("New page", "Credit Cards"), cats)
        self.assertIn(("Page removed", "Offers"), cats)
        # A moved lastmod alone is never a feed record; it only
        # queues a deep diff (asserted via queue below).
        self.assertFalse(any(r["category"].startswith("Page updated")
                             for r in records))
        # blog lastmod must not surface as a DA record
        self.assertFalse(any(r["page_type"] == "Blog / Content"
                             for r in records))
        # new DA page + lastmod DA page queued for deep diff
        self.assertTrue(queue)

    def test_rotation_bucket_stable_and_spread(self):
        urls = [f"https://example.invalid/page-{i}" for i in range(700)]
        buckets = [checker.rotation_bucket(u) for u in urls]
        self.assertTrue(all(0 <= b <= 6 for b in buckets))
        self.assertEqual(buckets, [checker.rotation_bucket(u) for u in urls])
        for b in range(7):  # every weekday gets a fair share
            self.assertGreater(buckets.count(b), 50)


class FakeFetcher:
    """Serves fixture content by URL; can be told to fail or redirect."""

    def __init__(self, pages, fail=(), redirects=None):
        self.pages = pages            # url -> html/xml text
        self.fail = set(fail)
        self.redirects = redirects or {}

    def discover_sitemaps(self, website):
        return []

    def fetch(self, url):
        if url in self.fail:
            raise checker.FetchError(url, "HTTP 403 Forbidden", 403)
        if url not in self.pages:
            raise checker.FetchError(url, "HTTP 404 Not Found", 404)
        return {"final_url": self.redirects.get(url, url), "status": 200,
                "content_type": "text/html",
                "body": self.pages[url].encode()}


def fake_config():
    return {
        "pdp": {"daily_cap_per_company": 150,
                "alert_cap_per_company": 5},
        "companies": [{
            "id": "fakebank", "name": "FakeBank", "is_my_company": True,
            "website": "https://example.invalid/",
            "sitemaps": ["https://example.invalid/sitemap.xml"],
            "priority_pages": [{
                "page_type": "FD Rates",
                "url": "https://example.invalid/fixed-deposit",
                "enabled": True}],
            "missing_slots": ["Offers (no stable hub)"],
        }, {
            "id": "blockedbank", "name": "BlockedBank",
            "is_my_company": False,
            "website": "https://blocked.invalid/",
            "sitemaps": ["https://blocked.invalid/sitemap.xml"],
            "priority_pages": [{
                "page_type": "Homepage",
                "url": "https://blocked.invalid/",
                "enabled": True}],
            "missing_slots": [],
        }],
    }


class TestFullRun(unittest.TestCase):
    def test_baseline_then_change_then_failure_resilience(self):
        fd_v1 = (FIXTURES / "fake-bank-fd-v1.html").read_text()
        fd_v2 = (FIXTURES / "fake-bank-fd-v2.html").read_text()
        sm_v1 = (FIXTURES / "sitemap-v1.xml").read_text()
        sm_v2 = (FIXTURES / "sitemap-v2.xml").read_text()
        day1 = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
        day2 = day1 + timedelta(days=1)

        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"

            # Run 1: baseline. BlockedBank fails everything — run survives.
            pages = {"https://example.invalid/sitemap.xml": sm_v1,
                     "https://example.invalid/fixed-deposit": fd_v1}
            fetcher = FakeFetcher(pages, fail={
                "https://blocked.invalid/sitemap.xml",
                "https://blocked.invalid/"})
            meta = checker.run(fake_config(), data, fetcher, day1)
            self.assertEqual(meta["new_changes_this_run"], 0)
            self.assertTrue(meta["companies"]["fakebank"]["baseline_run"])
            alert_types = {a["type"] for a in meta["alerts"]}
            self.assertIn("fetch_failure", alert_types)
            self.assertIn("sitemap_failure", alert_types)
            changes = json.loads((data / "changes.json").read_text())
            self.assertEqual(changes["change_count"], 0)
            self.assertTrue((data / "snapshots" / "fakebank"
                             / "sitemap.json").exists())

            # Run 2: FD rate change + sitemap changes appear in feed.
            pages = {"https://example.invalid/sitemap.xml": sm_v2,
                     "https://example.invalid/fixed-deposit": fd_v2}
            # deep-diff queue will try to fetch new/lastmod URLs; serve
            # them the FD page so they baseline cleanly.
            for url in ("https://example.invalid/credit-card/new-card",
                        "https://example.invalid/savings-account"):
                pages[url] = fd_v1
            fetcher = FakeFetcher(pages, fail={
                "https://blocked.invalid/sitemap.xml",
                "https://blocked.invalid/"})
            meta = checker.run(fake_config(), data, fetcher, day2)
            self.assertGreater(meta["new_changes_this_run"], 0)
            changes = json.loads((data / "changes.json").read_text())
            cats = {(c["category"], c["company"]) for c in changes["changes"]}
            self.assertIn(("Rate change", "FakeBank"), cats)
            self.assertIn(("New page", "FakeBank"), cats)
            # every record carries the frontend contract fields
            for c in changes["changes"]:
                for field in ("id", "company_id", "company",
                              "is_my_company", "page_type", "url",
                              "detected_at", "source_layer", "category",
                              "importance", "summary", "before", "after",
                              "status"):
                    self.assertIn(field, c)
            # meta freshness + honest per-bank status
            meta_file = json.loads((data / "meta.json").read_text())
            self.assertEqual(meta_file["last_run_at"],
                             checker.iso(day2))
            self.assertEqual(
                meta_file["companies"]["blockedbank"]
                ["priority_pages_failed"], 1)

            # Run 3 (100 days later, same content): history pruned to 90d.
            day3 = day2 + timedelta(days=100)
            meta = checker.run(fake_config(), data, fetcher, day3)
            changes = json.loads((data / "changes.json").read_text())
            self.assertEqual(changes["change_count"], 0)

    def test_redirect_change_alerts(self):
        fd_v1 = (FIXTURES / "fake-bank-fd-v1.html").read_text()
        sm_v1 = (FIXTURES / "sitemap-v1.xml").read_text()
        day1 = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            pages = {"https://example.invalid/sitemap.xml": sm_v1,
                     "https://example.invalid/fixed-deposit": fd_v1}
            checker.run(fake_config(), data, FakeFetcher(pages), day1)
            moved = FakeFetcher(pages, redirects={
                "https://example.invalid/fixed-deposit":
                    "https://example.invalid/deposits/fd"})
            meta = checker.run(fake_config(), data, moved,
                               day1 + timedelta(days=1))
            self.assertIn("redirect_changed",
                          {a["type"] for a in meta["alerts"]})
            changes = json.loads((data / "changes.json").read_text())
            self.assertIn("Redirect changed",
                          {c["category"] for c in changes["changes"]})


if __name__ == "__main__":
    unittest.main()


class TestPdpDiscovery(unittest.TestCase):
    def setUp(self):
        self.settings = checker.pdp_settings({})

    def test_product_urls_match(self):
        cases = {
            "https://b.invalid/credit-card/platinum": "Credit Cards",
            "https://b.invalid/personal-banking/loans/personal-loan":
                "Personal Loan",
            "https://b.invalid/accounts/savings-account/quantum":
                "Savings Account",
            "https://b.invalid/accounts/current-account": "Current Account",
            "https://b.invalid/fixed-deposit": "FD / Deposits",
            "https://b.invalid/home-loan": "Home Loan",
            "https://b.invalid/interest-rates": "Rates & Charges",
            "https://b.invalid/offers/festive-sale": "Offers",
            "https://b.invalid/fastag": "FASTag",
            "https://b.invalid/mutual-funds": "Investments / Mutual Funds",
            "https://b.invalid/nri/accounts": "NRI Accounts",
        }
        for url, page_type in cases.items():
            match = checker.pdp_match(url, self.settings)
            self.assertIsNotNone(match, url)
            self.assertEqual(match[0], page_type, url)

    def test_non_product_urls_excluded(self):
        for url in (
                "https://b.invalid/blog/credit-card-tips",
                "https://b.invalid/branch-locator/mumbai",
                "https://b.invalid/atm/mumbai",
                "https://b.invalid/careers",
                "https://b.invalid/about-us",
                "https://b.invalid/credit-card/faqs",
                "https://b.invalid/credit-card/apply",
                "https://b.invalid/personal-loan/apply-now",
                "https://b.invalid/login",
                "https://b.invalid/help/savings-account",
                "https://b.invalid/hi/credit-card/platinum",
                "https://b.invalid/",
        ):
            self.assertIsNone(checker.pdp_match(url, self.settings), url)

    def test_discover_dedupes_and_orders_by_importance(self):
        entries = {
            "https://b.invalid/offers/sale": "2026-12-01",
            "https://b.invalid/credit-card/platinum/": "2026-12-01",
            "https://b.invalid/credit-card/platinum": "2026-12-01",
            "https://b.invalid/blog/how-to-save": "2026-12-01",
            "https://b.invalid/personal-loan": "2026-12-01",
        }
        pdps = checker.discover_pdps(entries, self.settings)
        self.assertEqual([t for _, t, _ in pdps],
                         ["Credit Cards", "Personal Loan", "Offers"])

    def test_config_patterns_override_defaults(self):
        config = {"pdp": {"daily_cap_per_company": 7,
                          "include_patterns": [
                              {"page_type": "Widgets",
                               "pattern": "widget"}],
                          "exclude_patterns": ["widget-pro"]}}
        settings = checker.pdp_settings(config)
        self.assertEqual(settings["daily_cap"], 7)
        self.assertEqual(
            checker.pdp_match("https://b.invalid/widget", settings)[0],
            "Widgets")
        self.assertIsNone(
            checker.pdp_match("https://b.invalid/widget-pro", settings))
        self.assertIsNone(
            checker.pdp_match("https://b.invalid/credit-card", settings))


class TestPdpSitemapDiff(unittest.TestCase):
    def test_new_pdp_high_non_pdp_ignored(self):
        old = {"https://b.invalid/credit-card/old": "2026-12-01",
               "https://b.invalid/blog/old-post": "2026-12-01",
               "https://b.invalid/savings-account": "2026-12-01"}
        new = {"https://b.invalid/credit-card/new-metal": "2026-12-16",
               "https://b.invalid/blog/new-post": "2026-12-16",
               "https://b.invalid/savings-account": "2026-12-16",
               "https://b.invalid/branch/new-branch": "2026-12-16"}
        records, queue = checker.diff_sitemap(
            COMPANY, old, new,
            datetime(2026, 12, 19, tzinfo=timezone.utc))
        by_cat = {(r["category"], r["page_type"], r["importance"])
                  for r in records}
        self.assertIn(("New page", "Credit Cards", "High"), by_cat)
        self.assertIn(("Page removed", "Credit Cards", "Medium"), by_cat)
        # lastmod move: queued for deep diff, not a feed record
        self.assertFalse(any(r["category"].startswith("Page updated")
                             for r in records))
        # blog/branch churn produces nothing
        self.assertFalse(any("blog" in r["url"] or "branch" in r["url"]
                             for r in records))
        self.assertEqual({u for u, _ in queue},
                         {"https://b.invalid/credit-card/new-metal",
                          "https://b.invalid/savings-account"})


class TestPdpSelection(unittest.TestCase):
    def _pdps(self, n):
        return [(f"https://b.invalid/credit-card/card-{i}",
                 "Credit Cards", 0) for i in range(n)]

    def test_all_fit_checked_daily(self):
        day = datetime(2026, 12, 17, tzinfo=timezone.utc)
        chosen = checker.select_pdps(self._pdps(10), 150, 3, day)
        self.assertEqual(len(chosen), 10)
        self.assertTrue(all(layer == "sitemap-deep"
                            for _, _, layer in chosen))

    def test_cap_and_weekly_rotation_deterministic(self):
        pdps = self._pdps(700)
        monday = datetime(2026, 12, 14, 1, 30, tzinfo=timezone.utc)
        seen = set()
        for offset in range(7):
            day = monday + timedelta(days=offset)
            chosen = checker.select_pdps(
                pdps, 100, day.weekday(), day)
            self.assertLessEqual(len(chosen), 100)
            # deterministic: same inputs, same selection
            self.assertEqual(chosen, checker.select_pdps(
                pdps, 100, day.weekday(), day))
            seen.update(u for u, _, _ in chosen)
        # every PDP checked at least once across the week
        self.assertEqual(seen, {u for u, _, _ in pdps})
        self.assertEqual(checker.pdp_cycle_days(700, 100), 7)
        self.assertEqual(checker.pdp_cycle_days(50, 100), 1)
        self.assertGreater(checker.pdp_cycle_days(2000, 100), 7)

    def test_new_pdp_jumps_queue_within_cap(self):
        pdps = self._pdps(700)
        day = datetime(2026, 12, 14, 1, 30, tzinfo=timezone.utc)
        queue = [("https://b.invalid/credit-card/card-699",
                  "Credit Cards")]
        chosen = checker.select_pdps(pdps, 100, 0, day, queue)
        self.assertEqual(chosen[0],
                         ("https://b.invalid/credit-card/card-699",
                          "Credit Cards", "sitemap-deep"))
        self.assertLessEqual(len(chosen), 100)


class TestAlertCapping(unittest.TestCase):
    def test_fetch_failures_capped_with_summary(self):
        alerts = [{
            "company_id": "b", "company": "B", "type": "fetch_failure",
            "url": f"https://b.invalid/p{i}", "reason": "HTTP 403",
            "http_status": 403, "consecutive_failures": 1,
            "detected_at": "2026-12-17T00:00:00Z"} for i in range(12)]
        alerts.append({
            "company_id": "b", "company": "B", "type": "no_sitemap",
            "url": "", "reason": "none",
            "detected_at": "2026-12-17T00:00:00Z"})
        capped = checker.cap_alerts(alerts, 5)
        failures = [a for a in capped if a["type"] == "fetch_failure"]
        self.assertEqual(len(failures), 6)  # 5 kept + 1 summary
        summary = [a for a in failures if a.get("suppressed_count")]
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]["suppressed_count"], 7)
        self.assertIn("no_sitemap", {a["type"] for a in capped})


class TestPdpFullRun(unittest.TestCase):
    def test_meta_pdp_fields_and_non_pdp_ignored(self):
        fd_v1 = (FIXTURES / "fake-bank-fd-v1.html").read_text()
        sm_v1 = (FIXTURES / "sitemap-v1.xml").read_text()
        sm_v2 = (FIXTURES / "sitemap-v2.xml").read_text()
        day1 = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            pages = {"https://example.invalid/sitemap.xml": sm_v1,
                     "https://example.invalid/fixed-deposit": fd_v1,
                     "https://example.invalid/personal-banking/accounts/"
                     "savings-account": fd_v1,
                     "https://example.invalid/cards/credit-card/platinum":
                     fd_v1,
                     "https://example.invalid/offers/festive-sale": fd_v1}
            meta = checker.run(fake_config(), data, FakeFetcher(pages),
                               day1)
            bank = meta["companies"]["fakebank"]
            # savings + credit-card + offers PDPs; blog + homepage not PDPs
            self.assertEqual(bank["pdp_count"], 3)
            self.assertEqual(bank["pdp_checked"], 3)
            self.assertEqual(bank["pdp_daily_cap"], 150)
            self.assertEqual(bank["pdp_rotation_cycle_days"], 1)
            self.assertEqual(meta["new_changes_this_run"], 0)

            pages["https://example.invalid/sitemap.xml"] = sm_v2
            pages["https://example.invalid/cards/credit-card/"
                  "metal-cashback"] = fd_v1
            meta = checker.run(fake_config(), data, FakeFetcher(pages),
                               day1 + timedelta(days=1))
            changes = json.loads((data / "changes.json").read_text())
            self.assertFalse(any("blog" in c["url"]
                                 for c in changes["changes"]))
            self.assertIn(("New page", "Credit Cards"),
                          {(c["category"], c["page_type"])
                           for c in changes["changes"]})


class TestPdpsCatalogue(unittest.TestCase):
    def test_full_run_catalogue_covered_and_blocked(self):
        fd_v1 = (FIXTURES / "fake-bank-fd-v1.html").read_text()
        sm_v1 = (FIXTURES / "sitemap-v1.xml").read_text()
        day1 = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            pages = {"https://example.invalid/sitemap.xml": sm_v1,
                     "https://example.invalid/fixed-deposit": fd_v1,
                     "https://example.invalid/personal-banking/accounts/"
                     "savings-account": fd_v1,
                     "https://example.invalid/cards/credit-card/platinum":
                     fd_v1,
                     "https://example.invalid/offers/festive-sale": fd_v1}
            fetcher = FakeFetcher(pages, fail={
                "https://blocked.invalid/sitemap.xml",
                "https://blocked.invalid/"})
            checker.run(fake_config(), data, fetcher, day1)
            catalogue = json.loads((data / "pdps.json").read_text())
            self.assertEqual(catalogue["generated_at"],
                             checker.iso(day1))

            fake = catalogue["companies"]["fakebank"]
            self.assertEqual(fake["coverage_status"], "covered")
            self.assertTrue(fake["is_my_company"])
            self.assertFalse(fake["truncated"])
            # priority FD page + 3 discovered PDPs, priority first
            self.assertEqual(fake["total_pdp_count"], 4)
            first = fake["pdps"][0]
            self.assertEqual(first["url"],
                             "https://example.invalid/fixed-deposit")
            self.assertTrue(first["is_priority"])
            # priority page not in sitemap keeps its configured type
            self.assertEqual(first["category"], "FD Rates")
            self.assertIn("Fixed Deposit", first["title"])
            self.assertEqual(first["last_checked_at"],
                             checker.iso(day1))
            self.assertIsNone(first["last_change_at"])
            self.assertEqual(first["change_count_30d"], 0)
            cats = [p["category"] for p in fake["pdps"]]
            self.assertEqual(cats, ["FD Rates", "Credit Cards",
                                    "Savings Account", "Offers"])
            self.assertTrue(all(p["title"] for p in fake["pdps"]))

            blocked = catalogue["companies"]["blockedbank"]
            self.assertEqual(blocked["coverage_status"], "blocked")
            self.assertEqual(blocked["total_pdp_count"], 1)
            only = blocked["pdps"][0]
            self.assertEqual(only["url"], "https://blocked.invalid/")
            self.assertTrue(only["is_priority"])
            self.assertIsNone(only["title"])
            self.assertIsNone(only["last_checked_at"])

    def test_cap_truncation_and_last_change_from_history(self):
        day = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
        company = {"id": "fakebank", "name": "FakeBank",
                   "is_my_company": True}
        pdps = [(f"https://b.invalid/credit-card/card-{i}",
                 "Credit Cards", 0) for i in range(10)]
        inputs = {"fakebank": {
            "priority": [("https://b.invalid/", "Homepage")],
            "pdps": pdps, "catalogue_cap": 3}}
        status = {"fakebank": {"sitemap_entry_count": 100,
                               "priority_pages_checked": 1,
                               "priority_pages_failed": 0}}
        history = [
            {"company_id": "fakebank",
             "url": "https://b.invalid/credit-card/card-0",
             "detected_at": checker.iso(day - timedelta(days=40))},
            {"company_id": "fakebank",
             "url": "https://b.invalid/credit-card/card-0",
             "detected_at": checker.iso(day - timedelta(days=2))},
            {"company_id": "fakebank",
             "url": "https://b.invalid/credit-card/card-0",
             "detected_at": checker.iso(day - timedelta(days=5))},
            {"company_id": "otherbank",
             "url": "https://b.invalid/credit-card/card-0",
             "detected_at": checker.iso(day)},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = checker.SnapshotStore(Path(tmp) / "data")
            catalogue = checker.build_pdps_catalogue(
                [company], status, inputs, store, history, day)
        bank = catalogue["companies"]["fakebank"]
        self.assertEqual(bank["coverage_status"], "covered")
        self.assertEqual(bank["total_pdp_count"], 11)
        self.assertTrue(bank["truncated"])
        self.assertEqual(len(bank["pdps"]), 3)
        self.assertTrue(bank["pdps"][0]["is_priority"])
        card0 = bank["pdps"][1]
        self.assertEqual(card0["url"],
                         "https://b.invalid/credit-card/card-0")
        self.assertEqual(card0["last_change_at"],
                         checker.iso(day - timedelta(days=2)))
        # 40-day-old change counts for last_change_at history only,
        # not the 30-day count; other bank's record ignored
        self.assertEqual(card0["change_count_30d"], 2)
        self.assertIsNone(card0["title"])  # never fetched

    def test_coverage_status_rules(self):
        self.assertEqual(checker.coverage_status(
            {"sitemap_entry_count": 10, "priority_pages_checked": 2,
             "priority_pages_failed": 0}), "covered")
        self.assertEqual(checker.coverage_status(
            {"sitemap_entry_count": 0, "priority_pages_checked": 0,
             "priority_pages_failed": 2}), "blocked")
        self.assertEqual(checker.coverage_status(
            {"sitemap_entry_count": 0, "priority_pages_checked": 4,
             "priority_pages_failed": 0}), "partial")
        self.assertEqual(checker.coverage_status(
            {"sitemap_entry_count": 10, "priority_pages_checked": 2,
             "priority_pages_failed": 1}), "partial")


class TestFeedNoiseGuards(unittest.TestCase):
    """20 Dec 2026: first-discovery/bot-wall noise must never reach
    the team feed; genuine new pages still must."""

    DAY = datetime(2026, 12, 19, tzinfo=timezone.utc)

    def test_stale_lastmod_first_discovery_baselines_silently(self):
        old = {"https://b.invalid/credit-card/old": "2026-12-01"}
        new = dict(old, **{
            "https://b.invalid/credit-card/legacy": "2022-02-17"})
        stats = {}
        records, queue = checker.diff_sitemap(
            COMPANY, old, new, self.DAY, stats=stats)
        self.assertEqual(records, [])
        self.assertEqual(queue, [])
        self.assertEqual(stats["new_pages_silenced"], 1)

    def test_fresh_new_page_still_surfaces(self):
        old = {"https://b.invalid/credit-card/old": "2026-12-01"}
        new = dict(old, **{
            "https://b.invalid/credit-card/new-metal": "2026-12-18"})
        records, queue = checker.diff_sitemap(COMPANY, old, new, self.DAY)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["category"], "New page")
        self.assertEqual(records[0]["importance"], "High")
        self.assertEqual(queue[0][0],
                         "https://b.invalid/credit-card/new-metal")

    def test_bulk_sitemap_expansion_rebaselines_silently(self):
        old = {"https://b.invalid/credit-card/old": "2026-12-01"}
        new = dict(old)
        for i in range(checker.BULK_SITEMAP_CHANGE_LIMIT + 5):
            new[f"https://b.invalid/credit-card/card-{i}"] = "2026-12-18"
        stats = {}
        records, queue = checker.diff_sitemap(
            COMPANY, old, new, self.DAY, stats=stats)
        self.assertEqual(records, [])
        self.assertEqual(queue, [])
        self.assertTrue(stats["bulk_sitemap_rebaseline"])

    def test_bulk_removal_rebaselines_silently(self):
        old = {f"https://b.invalid/credit-card/card-{i}": "2026-12-01"
               for i in range(checker.BULK_SITEMAP_CHANGE_LIMIT + 5)}
        records, _ = checker.diff_sitemap(COMPANY, old, {}, self.DAY)
        self.assertEqual(records, [])

    def test_bot_wall_is_failure_not_redirect_change(self):
        fd_v1 = (FIXTURES / "fake-bank-fd-v1.html").read_text()
        sm_v1 = (FIXTURES / "sitemap-v1.xml").read_text()
        day1 = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            pages = {"https://example.invalid/sitemap.xml": sm_v1,
                     "https://example.invalid/fixed-deposit": fd_v1}
            checker.run(fake_config(), data, FakeFetcher(pages), day1)
            wall = FakeFetcher(pages, redirects={
                "https://example.invalid/fixed-deposit":
                    "https://validate.perfdrive.com/?ssa=token1"})
            meta = checker.run(fake_config(), data, wall,
                               day1 + timedelta(days=1))
            changes = json.loads((data / "changes.json").read_text())
            self.assertNotIn("Redirect changed",
                             {c["category"] for c in changes["changes"]})
            self.assertIn("Bot wall", " ".join(
                a["reason"] for a in meta["alerts"]))
            # Third run, wall token changed: still no feed record.
            wall2 = FakeFetcher(pages, redirects={
                "https://example.invalid/fixed-deposit":
                    "https://validate.perfdrive.com/?ssa=token2"})
            checker.run(fake_config(), data, wall2,
                        day1 + timedelta(days=2))
            changes = json.loads((data / "changes.json").read_text())
            self.assertEqual(changes["change_count"], 0)

    def test_query_token_only_redirect_is_not_a_change(self):
        fd_v1 = (FIXTURES / "fake-bank-fd-v1.html").read_text()
        sm_v1 = (FIXTURES / "sitemap-v1.xml").read_text()
        day1 = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            pages = {"https://example.invalid/sitemap.xml": sm_v1,
                     "https://example.invalid/fixed-deposit": fd_v1}
            checker.run(fake_config(), data, FakeFetcher(pages, redirects={
                "https://example.invalid/fixed-deposit":
                    "https://example.invalid/fixed-deposit?x=1"}), day1)
            checker.run(fake_config(), data, FakeFetcher(pages, redirects={
                "https://example.invalid/fixed-deposit":
                    "https://example.invalid/fixed-deposit?x=2"}),
                day1 + timedelta(days=1))
            changes = json.loads((data / "changes.json").read_text())
            self.assertEqual(changes["change_count"], 0)

    def test_clean_history_records_removes_only_noise(self):
        def rec(layer, category, day="2026-12-19", summary="x"):
            return {"company_id": "b", "source_layer": layer,
                    "category": category, "summary": summary,
                    "before": [], "after": [],
                    "detected_at": f"{day}T00:00:00Z"}
        records = [rec("priority", "Rate change"),
                   rec("sitemap-lastmod", "Page updated (lastmod)"),
                   rec("rotation", "Redirect changed",
                       summary="to https://validate.perfdrive.com/?a=1"),
                   rec("sitemap-new", "New page", day="2026-12-18")]
        records += [rec("sitemap-new", "New page")
                    for _ in range(checker.BULK_SITEMAP_CHANGE_LIMIT + 1)]
        kept, removed = checker.clean_history_records(records)
        self.assertEqual(removed,
                         2 + checker.BULK_SITEMAP_CHANGE_LIMIT + 1)
        self.assertEqual({r["category"] for r in kept},
                         {"Rate change", "New page"})
        self.assertEqual(len(kept), 2)

    def test_partial_sitemap_skips_inventory_diff(self):
        fd_v1 = (FIXTURES / "fake-bank-fd-v1.html").read_text()
        sm_v1 = (FIXTURES / "sitemap-v1.xml").read_text()
        day1 = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            pages = {"https://example.invalid/sitemap.xml": sm_v1,
                     "https://example.invalid/fixed-deposit": fd_v1}
            checker.run(fake_config(), data, FakeFetcher(pages), day1)
            stored = (data / "snapshots" / "fakebank"
                      / "sitemap.json").read_text()
            # Next run the sitemap fetch fails: no fake mass removal,
            # stored inventory untouched.
            meta = checker.run(fake_config(), data, FakeFetcher(
                pages, fail={"https://example.invalid/sitemap.xml"}),
                day1 + timedelta(days=1))
            changes = json.loads((data / "changes.json").read_text())
            self.assertEqual(changes["change_count"], 0)
            self.assertEqual((data / "snapshots" / "fakebank"
                              / "sitemap.json").read_text(), stored)
            self.assertFalse(
                meta["companies"]["fakebank"]["sitemap_complete"])


class TestVolatileNoise(unittest.TestCase):
    def test_counter_and_date_only_diff_is_no_record(self):
        old = checker.extract(
            "<html><head><title>FD</title></head><body>"
            "<p>19th DECEMBER, 2026</p><p>66,679 PEOPLE ARE INTERESTED</p>"
            "<p>294 Views</p><p>Fixed deposit at 7.10%</p></body></html>")
        new = checker.extract(
            "<html><head><title>FD</title></head><body>"
            "<p>20th DECEMBER, 2026</p><p>64,945 PEOPLE ARE INTERESTED</p>"
            "<p>304 Views</p><p>Fixed deposit at 7.10%</p></body></html>")
        self.assertIsNone(checker.diff_page(
            COMPANY, "FD Rates", "https://x.invalid/fd",
            old, new, "priority", checker.now_utc()))

    def test_clean_history_drops_volatile_and_bot_stub_keeps_rate(self):
        def rec(before, after, title_after="FD Rates", category="Content change"):
            return {"company_id": "b", "source_layer": "priority",
                    "category": category, "summary": "x",
                    "before": before, "after": after,
                    "title_after": title_after,
                    "detected_at": "2026-12-20T00:00:00Z"}
        records = [
            rec(["66,679 PEOPLE ARE INTERESTED"],
                ["64,945 PEOPLE ARE INTERESTED"]),
            rec(["*Applicable for 18th", "279 Views"],
                ["*Applicable for 19th", "294 Views"]),
            rec(["APPLY NOW"], [], title_after="Request Rejected"),
            rec(["19th DECEMBER, 2026", "7.35%"],
                ["20th DECEMBER, 2026", "7.95%"],
                category="Rate change"),
        ]
        kept, removed = checker.clean_history_records(records)
        self.assertEqual(removed, 3)
        self.assertEqual([r["category"] for r in kept], ["Rate change"])
