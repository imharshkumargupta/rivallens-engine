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
            COMPANY, old, new, checker.now_utc())
        cats = {(r["category"], r["page_type"]) for r in records}
        self.assertIn(("New page", "Credit Cards"), cats)
        self.assertIn(("Page removed", "Offers"), cats)
        self.assertTrue(any(r["category"].startswith("Page updated")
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
        "rotation_cap_per_company": 80,
        "deep_diff_cap_per_company": 120,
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
