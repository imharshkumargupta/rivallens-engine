#!/usr/bin/env python3
"""
RivalLens engine — scheduled competitor page change checker.

AI Studio is the frontend; this repo is only the engine. A daily GitHub
Actions run executes this script, which:

  Scope is product pages (PDPs) only — Harsh's decision 2026-12-17.
  Blog / branch / ATM / careers / legal / FAQ / help / apply / login
  pages are out of scope and never create change records.

  Layer 1  Sitemap watch (PDPs only): PDPs are auto-discovered from
           each bank's sitemap by URL pattern (config.json "pdp").
           Only a genuinely new product page surfaces (High): a page
           whose sitemap lastmod is old, or one of a bulk batch, is a
           pre-existing page the sitemap only just started listing —
           it baselines silently, never as a feed change. A moved
           lastmod alone is not a feed change either; it only queues
           a deep diff, and the feed record comes from real content
           diff. Non-PDP sitemap churn is ignored completely.
  Layer 2  Deep diff, daily: configured priority pages first (always,
           every day), then discovered PDPs up to a per-company daily
           cap (default 150 deep diffs/company/day including priority
           pages), ordered by product-category importance. New /
           lastmod-moved PDPs jump the queue the same run.
  Layer 3  PDP overflow rotation: if a bank has more PDPs than the
           daily cap allows, the overflow is split into 7 deterministic
           weekday buckets, so every PDP is deep-diffed at least
           weekly (as long as PDP count <= ~7x the daily slots; beyond
           that the bucket start rotates weekly and the cycle lengthens
           — see pdp_rotation_cycle_days in meta.json).

Output (committed back to the repo, fetched by the AI Studio app):
  data/changes.json   rolling 90-day change history
  data/meta.json      last run, per-bank coverage/status, alerts
  data/pdps.json      PDP catalogue per bank (url, category, title,
                      last checked/change) for the side-by-side
                      page-comparison view
  data/snapshots/     last snapshot per page + sitemap inventories

Rules: public pages only, robots.txt respected, per-host rate limiting,
honest User-Agent, rule-based classification (no API key, zero cost).
One bank blocking us must never crash the run — failures are recorded
as alerts in meta.json and the run continues.

Usage:
  python3 checker.py                  # live run (GitHub Actions)
  python3 checker.py --config config.json --data-dir data
  python3 -m unittest discover -s tests   # fixture tests, no network
"""
import argparse
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

SCHEMA_VERSION = 1
USER_AGENT = "RivalLensBot/1.0 (+competitor page change monitoring; public pages only)"
FETCH_DELAY_SEC = 2.0            # polite gap between requests to same host
FETCH_TIMEOUT_SEC = 30
MAX_SITEMAP_CHILDREN = 50        # per sitemap index
MAX_SITEMAP_ENTRIES = 60000      # per bank, safety cap
HISTORY_DAYS = 90                # rolling change history kept in changes.json
# A PDP first seen in a sitemap is only a feed-worthy "new page" if its
# lastmod is this fresh. Older = pre-existing page the sitemap only just
# started listing (first discovery) -> baseline silently. ICICI's
# sitemap expansion on 2026-12-19 listed 148 such pages at once, most
# with lastmods from 2021-2025; none were new products.
NEW_PAGE_MAX_AGE_DAYS = 14
# More new (or removed) PDPs than this in one run for one bank is a
# sitemap re-publish/expansion, not a product launch -> re-baseline
# silently. Genuine launches are a handful of pages.
BULK_SITEMAP_CHANGE_LIMIT = 25
# Bot-wall / challenge redirect hosts. A fetch landing here did not
# read the page: it is a fetch failure, never a "redirect changed"
# record, and its content must never become the page snapshot.
# (Federal Bank's Radware wall tokenises the URL per request, which
# otherwise looks like a redirect change on every page, every day.)
BOT_WALL_HOSTS = ("perfdrive.com", "validate.perfdrive.com")
BOT_WALL_PATH_WORDS = ("captcha", "challenge", "botmanager", "validate")
# Some banks answer a bot check at the page's own URL with a stub page
# (SBI: title "Request Rejected"). That is a fetch failure, not content.
BOT_WALL_TITLES = ("request rejected", "access denied",
                   "attention required", "are you a robot",
                   "verify you are human", "bot detection")
IST = timezone(timedelta(hours=5, minutes=30))

SKIP_TAGS = {"script", "style", "noscript", "svg", "header", "footer",
             "nav", "aside", "form"}
NOISE_PATTERNS = [
    re.compile(r"\b\d{1,2}[-/ ](?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[-/ ,]+\d{4}\b", re.I),
    re.compile(r"\b(?:updated|last updated|as on|effective|w\.?e\.?f\.?)\b.*\d", re.I),
    re.compile(r"cookie|we use cookies|accept all", re.I),
    re.compile(r"\b\d{1,2}:\d{2}\s*(?:am|pm|ist)\b", re.I),
    re.compile(r"limited period offer ends|hurry|offer valid till", re.I),
    re.compile(r"^\s*(?:home|login|net ?banking|locate us|contact us|skip to)\s*$", re.I),
]
# Lines that change every day without the product changing: the date
# stamp on a rates page, view/interest counters. Seen live 18-20 Dec
# 2026 as 6 of the 7 "changes" on 20 Dec (ICICI "N PEOPLE ARE
# INTERESTED" x4, Axis "N Views", HDFC date stamp).
VOLATILE_LINE_PATTERNS = [
    re.compile(r"^\d{1,2}(?:st|nd|rd|th)\s+(?:jan|feb|mar|apr|may|jun|"
               r"jul|aug|sep|oct|nov|dec)[a-z]*,?\s+\d{4}$", re.I),
    re.compile(r"^\*?\s*applicable\s+(?:for|from)\s+"
               r"\d{1,2}(?:st|nd|rd|th)?$", re.I),
    re.compile(r"^[\d,]+\s+people\s+are\s+interested$", re.I),
    re.compile(r"^[\d,]+\s+views$", re.I),
]
NOISE_PATTERNS += VOLATILE_LINE_PATTERNS


def is_volatile_line(line) -> bool:
    return any(p.search(str(line).strip())
               for p in VOLATILE_LINE_PATTERNS)


def is_bot_wall_title(title) -> bool:
    t = " ".join(str(title or "").lower().split())
    return any(t == w or t.startswith(w) for w in BOT_WALL_TITLES)
RATE_RE = re.compile(r"\d+(?:\.\d+)?\s*%")
OFFER_WORDS = ("cashback", "offer", "discount", "reward points",
               "lifetime free", "zero joining", "no annual fee",
               "welcome benefit", "voucher")
FEE_WORDS = ("annual fee", "joining fee", "processing fee", "charges",
             "foreclosure", "prepayment")
ELIGIBILITY_WORDS = ("eligibility", "eligible", "minimum income",
                     "age limit", "credit score", "documents required")
CTA_WORDS = ("apply now", "open account", "apply online", "get started",
             "check eligibility", "book now", "open fd", "apply for")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def stable_id(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


# ---------------------------------------------------------------- extraction
class Extractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.meta_desc = "", ""
        self.headings, self.ctas, self.lines = [], [], []
        self._skip = 0
        self._capture = None
        self._buf = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in SKIP_TAGS:
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "meta" and a.get("name", "").lower() == "description":
            self.meta_desc = a.get("content", "").strip()
        if tag == "title":
            self._capture, self._buf = "title", []
        elif tag in ("h1", "h2", "h3"):
            self._capture, self._buf = tag, []
        elif tag in ("a", "button"):
            self._capture, self._buf = "cta", []
        elif tag in ("p", "li", "td", "th", "div", "span"):
            self._capture, self._buf = "text", []

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS and self._skip:
            self._skip -= 1
            return
        if self._skip or not self._capture:
            return
        text = " ".join("".join(self._buf).split())
        kind, self._capture, self._buf = self._capture, None, []
        if not text:
            return
        if kind == "title":
            self.title = text
        elif kind in ("h1", "h2", "h3"):
            self.headings.append(text)
            self.lines.append(text)
        elif kind == "cta":
            if any(w in text.lower() for w in CTA_WORDS) and len(text) < 60:
                self.ctas.append(text)
        else:
            self.lines.append(text)

    def handle_data(self, data):
        if not self._skip and self._capture:
            self._buf.append(data)


def clean_lines(lines):
    out, seen = [], set()
    for line in lines:
        line = " ".join(line.split())
        if len(line) < 4 or line.lower() in seen:
            continue
        if any(p.search(line) for p in NOISE_PATTERNS):
            continue
        seen.add(line.lower())
        out.append(line)
    return out


def extract(html: str) -> dict:
    p = Extractor()
    p.feed(html)
    snap = {
        "title": p.title,
        "meta_description": p.meta_desc,
        "headings": clean_lines(p.headings),
        "ctas": sorted(set(p.ctas)),
        "lines": clean_lines(p.lines),
    }
    snap["hash"] = hashlib.sha256(
        json.dumps(snap, sort_keys=True).encode()).hexdigest()[:16]
    return snap


# ------------------------------------------------------------- classification
def classify(before, after, old, new):
    joined_b = " ".join(before).lower()
    joined_a = " ".join(after).lower()
    rates_b = set(RATE_RE.findall(" ".join(before)))
    rates_a = set(RATE_RE.findall(" ".join(after)))
    if rates_b != rates_a and (rates_b or rates_a):
        return ("Rate change", "High",
                f"Rate changed: {sorted(rates_b)} -> {sorted(rates_a)}")
    if (any(w in joined_a for w in OFFER_WORDS)
            and not any(w in joined_b for w in OFFER_WORDS)):
        return "Offer change", "High", "New offer/cashback language appeared"
    if (any(w in joined_a for w in FEE_WORDS) != any(w in joined_b for w in FEE_WORDS)
            or any(w in joined_a for w in ELIGIBILITY_WORDS)
            != any(w in joined_b for w in ELIGIBILITY_WORDS)):
        return ("Fee / eligibility change", "High",
                "Fee or eligibility language changed")
    if old.get("ctas") != new.get("ctas"):
        return ("CTA / journey change", "Medium",
                f"CTA changed: {old.get('ctas')} -> {new.get('ctas')}")
    if old.get("headings") != new.get("headings") or old.get("title") != new.get("title"):
        return ("Headline / positioning change", "Medium",
                "Page headline or title changed")
    return "Content change", "Low", "Page content changed"


def make_record(company, page_type, url, layer, category, importance,
                summary, before, after, detected_at, extra=None):
    rec = {
        "id": stable_id(company["id"], url, layer, category,
                        iso(detected_at), summary),
        "company_id": company["id"],
        "company": company["name"],
        "is_my_company": bool(company.get("is_my_company")),
        "page_type": page_type,
        "url": url,
        "detected_at": iso(detected_at),
        "source_layer": layer,
        "category": category,
        "importance": importance,
        "summary": summary,
        "before": before,
        "after": after,
        "status": "new",
    }
    if extra:
        rec.update(extra)
    return rec


def diff_page(company, page_type, url, old, new, layer, detected_at):
    """old/new are extract() snapshots. Returns a change record or None."""
    if old and old["hash"] == new["hash"]:
        return None
    old_lines = old["lines"] if old else []
    before = [l for l in old_lines if l not in new["lines"]][:6]
    after = [l for l in new["lines"] if l not in old_lines][:6]
    if old and not before and not after and old["ctas"] == new["ctas"]:
        return None  # only noise changed
    category, importance, summary = classify(before, after, old or {}, new)
    return make_record(
        company, page_type, url, layer, category, importance, summary,
        before, after, detected_at,
        extra={"title_before": (old or {}).get("title", ""),
               "title_after": new["title"]})


# ------------------------------------------------------------------ sitemaps
NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}

# ------------------------------------------------------------ PDP discovery
# Product-page (PDP) scope, decided 2026-12-17: monitor product pages,
# not the whole site. Patterns live in config.json under "pdp" so they
# are editable and new banks inherit them; the lists below are the
# code defaults used when config has no "pdp" section (or a company
# overrides only part of it). Include patterns are ordered: first
# match wins and its position is the category-importance rank used to
# prioritise the daily deep-diff budget.
DEFAULT_PDP_INCLUDE = [
    ("Credit Cards", r"credit[-_]?cards?"),
    ("Personal Loan", r"personal[-_]?loans?"),
    ("Savings Account", r"savings?[-_]?accounts?|/savings?(/|$)"),
    ("Current Account", r"current[-_]?accounts?"),
    ("FD / Deposits",
     r"fixed[-_]?deposits?|recurring[-_]?deposits?|/fd(/|-|$)|"
     r"term[-_]?deposits?|/deposits?(/|$)"),
    ("Home Loan", r"home[-_]?loans?|housing[-_]?loans?|mortgages?"),
    ("Car / Auto Loan", r"(car|auto|vehicle|two[-_]?wheeler)[-_]?loans?"),
    ("Gold Loan", r"gold[-_]?loans?"),
    ("Business / MSME Loan",
     r"(business|msme|sme|working[-_]?capital|mudra)[-_]?loans?"),
    ("Education Loan", r"education[-_]?loans?|student[-_]?loans?"),
    ("Loan Against Property / Securities",
     r"loan[-_]?against|loans?[-_]?against"),
    ("Debit Cards", r"debit[-_]?cards?"),
    ("Prepaid / Forex Cards", r"prepaid[-_]?cards?|forex[-_]?cards?|"
     r"travel[-_]?cards?|multi[-_]?currency"),
    ("Rates & Charges",
     r"interest[-_]?rates?|/rates?(/|-|$)|fees?[-_]?and[-_]?charges|"
     r"service[-_]?charges|schedule[-_]?of[-_]?charges"),
    ("Offers", r"/offers?(/|-|$)|campaigns?|/deals?(/|$)"),
    ("FASTag", r"fastag"),
    ("Insurance", r"insurance|/life[-_]?cover|health[-_]?cover"),
    ("Investments / Mutual Funds",
     r"mutual[-_]?funds?|/investments?(/|$)|demat|trading[-_]?account|"
     r"wealth|portfolio[-_]?management|nps(/|-|$)"),
    ("NRI Accounts", r"/nri(/|-|$)|nre[-_]?account|nro[-_]?account|"
     r"fcnr"),
    ("Forex / Remittance", r"forex|remittance|money[-_]?transfer|"
     r"foreign[-_]?exchange"),
    ("Loans (other)", r"loans?"),
    ("Cards (other)", r"cards?"),
    ("Accounts (other)", r"accounts?"),
]
# Exclusions win over inclusions: a credit-card FAQ or an apply page
# is not a PDP. Language-variant duplicates are also excluded so the
# daily budget is spent on the canonical (English) product page.
DEFAULT_PDP_EXCLUDE = [
    r"blog|article|insights|finfirst|webstor|/news(/|$)|press[-_]?release|"
    r"media[-_]?centre|media[-_]?center",
    r"branch|/atm(/|-|$)|locate[-_]?us|find[-_]?us",
    r"careers?|/jobs?(/|$)|about[-_]?us|/about(/|$)|leadership|"
    r"investor|annual[-_]?report|/csr(/|$)",
    r"terms|privacy|legal|disclaimer|policy|policies|grievance|"
    r"complaint|ombudsman|fair[-_]?practice|code[-_]?of",
    r"faq|help|support|customer[-_]?care|contact|feedback|"
    r"service[-_]?request",
    r"apply|login|log[-_]?in|net[-_]?banking|internet[-_]?banking|"
    r"mobile[-_]?banking|register|sign[-_]?up|forgot|track[-_]?application",
    r"calculator|/forms?(/|$)|download|sitemap|/video|podcast|"
    r"webinar|glossary|/search(/|$)",
    r"/(hi|hindi|mr|marathi|ta|tamil|te|telugu|bn|bengali|gu|gujarati|"
    r"kn|kannada|ml|malayalam|pa|punjabi|or|odia|as|assamese)(/|$)",
]
DEFAULT_PDP_DAILY_CAP = 150      # deep diffs/company/day, incl. priority
DEFAULT_ALERT_CAP = 5            # fetch-failure alerts kept/company/run
DEFAULT_CATALOGUE_CAP = 300      # PDPs listed/company in pdps.json


def pdp_settings(config, company=None):
    """Merged PDP settings: code defaults <- config["pdp"] <-
    company["pdp"] (per-bank override). Compiles patterns once."""
    merged = {}
    for source in ((config or {}).get("pdp") or {},
                   (company or {}).get("pdp") or {}):
        merged.update(source)
    include = merged.get("include_patterns") or [
        {"page_type": name, "pattern": pat}
        for name, pat in DEFAULT_PDP_INCLUDE]
    exclude = merged.get("exclude_patterns") or DEFAULT_PDP_EXCLUDE
    return {
        "daily_cap": int(merged.get("daily_cap_per_company",
                                    DEFAULT_PDP_DAILY_CAP)),
        "alert_cap": int(merged.get("alert_cap_per_company",
                                    DEFAULT_ALERT_CAP)),
        "catalogue_cap": int(merged.get("catalogue_cap_per_company",
                                        DEFAULT_CATALOGUE_CAP)),
        "include": [(item["page_type"], re.compile(item["pattern"], re.I))
                    for item in include],
        "exclude": [re.compile(pat, re.I) for pat in exclude],
    }


def pdp_match(url, settings):
    """(page_type, rank) if url is a product page, else None.
    Rank = include-pattern order (lower = more important)."""
    path = urlparse(url).path.lower()
    if not path or path == "/":
        return None  # homepage is a priority page, not a PDP
    if any(p.search(path) for p in settings["exclude"]):
        return None
    for rank, (page_type, pattern) in enumerate(settings["include"]):
        if pattern.search(path):
            return page_type, rank
    return None


def is_pdp(url, settings):
    return pdp_match(url, settings) is not None


def categorise_url(url: str, settings=None) -> str:
    settings = settings or pdp_settings({})
    match = pdp_match(url, settings)
    return match[0] if match else "Other"


def discover_pdps(entries, settings):
    """All PDPs in a sitemap inventory, deduped (trailing-slash and
    fragment variants collapse), sorted by category importance, then
    shallower/shorter URL first (hub before variant), then URL."""
    found = {}
    for url in entries or {}:
        match = pdp_match(url, settings)
        if not match:
            continue
        key = url.split("#")[0].rstrip("/").lower()
        if key not in found:
            found[key] = (url, match[0], match[1])
    return sorted(found.values(),
                  key=lambda t: (t[2], t[0].count("/"), len(t[0]), t[0]))


def parse_sitemap(xml_text: str):
    """Returns (entries {url: lastmod}, child_sitemap_urls)."""
    root = ET.fromstring(xml_text)
    entries, children = {}, []
    for sm in root.findall("sm:sitemap", NS):
        loc = sm.findtext("sm:loc", "", NS).strip()
        if loc:
            children.append(loc)
    for u in root.findall("sm:url", NS):
        loc = u.findtext("sm:loc", "", NS).strip()
        if loc:
            entries[loc] = u.findtext("sm:lastmod", "", NS).strip()
    return entries, children


def _lastmod_date(value):
    """Sitemap lastmod -> date, or None if absent/unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(
            str(value).replace("Z", "+00:00")).date()
    except Exception:
        return None


def diff_sitemap(company, old: dict, new: dict, detected_at,
                 settings=None, stats=None):
    """PDP-only sitemap diff. Returns (records, deep_diff_queue
    [(url, page_type)]). Non-PDP new/removed/lastmod URLs produce no
    records and no queue entries — out of scope by design.

    Feed-noise guards (the team must only see real changes):
    - A first-seen PDP whose lastmod is older than
      NEW_PAGE_MAX_AGE_DAYS is a pre-existing page the sitemap only
      just started listing -> baseline silently (no record, no queue
      jump; it enters normal rotation like every other PDP).
    - A bulk batch (> BULK_SITEMAP_CHANGE_LIMIT new or removed PDPs
      in one run) is a sitemap re-publish/expansion, not a launch or
      a mass retirement -> re-baseline silently.
    - A moved lastmod is never a feed record by itself; it only
      queues a deep diff. If the content really changed, the deep
      diff emits the record with before/after lines.
    `stats`, if given, is filled with silenced counts for meta.json.
    """
    settings = settings or pdp_settings({})
    records, queue = [], []
    if stats is not None:
        stats.update({"new_pages_silenced": 0,
                      "removed_pages_silenced": 0,
                      "bulk_sitemap_rebaseline": False})
    detected_date = detected_at.astimezone(IST).date()

    new_pdps = []
    for url in sorted(set(new) - set(old)):
        match = pdp_match(url, settings)
        if match:
            new_pdps.append((url, match[0]))
    bulk_new = len(new_pdps) > BULK_SITEMAP_CHANGE_LIMIT
    for url, page_type in new_pdps:
        lastmod = _lastmod_date(new.get(url))
        # No lastmod at all: cannot prove the page is old, so a
        # non-bulk first sighting still surfaces (the bulk guard
        # above caps any flood from a sitemap expansion).
        fresh = (lastmod is None or
                 (detected_date - lastmod).days <= NEW_PAGE_MAX_AGE_DAYS)
        if bulk_new or not fresh:
            if stats is not None:
                stats["new_pages_silenced"] += 1
                stats["bulk_sitemap_rebaseline"] = (
                    stats["bulk_sitemap_rebaseline"] or bulk_new)
            continue
        records.append(make_record(
            company, page_type, url, "sitemap-new", "New page", "High",
            f"New {page_type} page on {company['name']}'s site",
            [], [url], detected_at, extra={"da_relevant": True}))
        queue.append((url, page_type))

    removed_pdps = []
    for url in sorted(set(old) - set(new)):
        match = pdp_match(url, settings)
        if match:
            removed_pdps.append((url, match[0]))
    bulk_removed = len(removed_pdps) > BULK_SITEMAP_CHANGE_LIMIT
    for url, page_type in removed_pdps:
        if bulk_removed:
            if stats is not None:
                stats["removed_pages_silenced"] += 1
                stats["bulk_sitemap_rebaseline"] = True
            continue
        records.append(make_record(
            company, page_type, url, "sitemap-removed", "Page removed",
            "Medium",
            f"{page_type} page removed from {company['name']}'s site "
            "(may be retired/redirected)",
            [url], [], detected_at, extra={"da_relevant": True}))

    for url in sorted(set(old) & set(new)):
        if old[url] and new[url] and old[url] != new[url]:
            match = pdp_match(url, settings)
            if match:
                queue.append((url, match[0]))
    return records, queue


def rotation_bucket(url: str) -> int:
    """Deterministic 0-6 bucket so each URL is deep-diffed one day/week."""
    return int(hashlib.sha256(url.encode()).hexdigest()[:8], 16) % 7


def select_pdps(pdps, slots, rotation_day, detected_at, priority_queue=()):
    """Choose today's PDP deep diffs within `slots` (daily cap minus
    priority pages already checked). pdps = discover_pdps() output,
    already importance-sorted. priority_queue = new/lastmod PDPs that
    must be checked today; they take slots first (layer sitemap-deep).

    If everything fits, all PDPs are checked daily (sitemap-deep).
    On overflow, PDPs are assigned to 7 balanced weekday buckets
    (stable hash order, dealt round-robin so bucket sizes differ by
    at most one — a plain hash-mod-7 bucket can overflow the cap and
    starve its tail). Today's bucket is checked (layer rotation),
    importance order inside the bucket; leftover slots fill with the
    most important remaining PDPs (sitemap-deep). If one bucket alone
    exceeds the slots (PDP count > 7x slots), its start offset rotates
    by ISO week so no PDP starves — cycle lengthens beyond a week,
    reported in meta.json.
    Returns [(url, page_type, layer)]."""
    if slots <= 0:
        return []
    by_url = {url: (url, page_type) for url, page_type, _ in pdps}
    selected, seen = [], set()
    for url, page_type in priority_queue:
        if url not in seen and len(selected) < slots:
            selected.append((url, page_type, "sitemap-deep"))
            seen.add(url)
    remaining = [(u, t) for u, t, _ in pdps if u not in seen]
    room = slots - len(selected)
    if room <= 0:
        return selected
    if len(remaining) <= room:
        return selected + [(u, t, "sitemap-deep") for u, t in remaining]
    dealt = sorted(remaining, key=lambda ut: stable_id(ut[0]))
    bucket_urls = {u for i, (u, _) in enumerate(dealt)
                   if i % 7 == rotation_day}
    bucket = [(u, t) for u, t in remaining if u in bucket_urls]
    if len(bucket) > room:
        week = detected_at.astimezone(IST).isocalendar()[1]
        start = (week * room) % len(bucket)
        bucket = bucket[start:] + bucket[:start]
    chosen = bucket[:room]
    chosen_urls = {u for u, _ in chosen}
    selected += [(u, t, "rotation") for u, t in chosen]
    room -= len(chosen)
    if room > 0:  # bucket smaller than budget: fill by importance
        for url, page_type in remaining:
            if room == 0:
                break
            if url not in chosen_urls:
                selected.append((url, page_type, "sitemap-deep"))
                room -= 1
    return selected


def pdp_cycle_days(pdp_count, slots):
    """Worst-case days between deep diffs for one PDP at this cap."""
    if pdp_count <= 0 or slots <= 0:
        return None
    if pdp_count <= slots:
        return 1
    return 7 * -(-pdp_count // (7 * slots))  # ceil to whole weeks


def cap_alerts(alerts, alert_cap):
    """Keep at most `alert_cap` fetch_failure alerts per company; the
    rest collapse into one summary alert (same type, plus a
    suppressed_count field) so meta.json stays readable and the
    frontend schema is unchanged. Other alert types are never capped.
    Order preserved, so priority-page failures (appended first) are
    the ones kept."""
    out, kept, suppressed = [], {}, {}
    for alert in alerts:
        if alert.get("type") == "fetch_failure":
            cid = alert["company_id"]
            if kept.get(cid, 0) >= alert_cap:
                suppressed.setdefault(cid, []).append(alert)
                continue
            kept[cid] = kept.get(cid, 0) + 1
        out.append(alert)
    for cid, extra in suppressed.items():
        first = extra[0]
        out.append({
            "company_id": cid, "company": first["company"],
            "type": "fetch_failure", "url": "",
            "reason": f"{len(extra)} more pages could not be fetched "
                      f"(alert list capped at {alert_cap} per bank)",
            "http_status": None,
            "consecutive_failures": max(
                a.get("consecutive_failures", 1) for a in extra),
            "suppressed_count": len(extra),
            "detected_at": first["detected_at"],
        })
    return out


# ------------------------------------------------------------- PDP catalogue
def coverage_status(status):
    """Same rules the frontend uses: covered = sitemap read and no
    priority page failed; blocked = no sitemap and no priority page
    could be checked; anything in between is partial."""
    if (status.get("sitemap_entry_count", 0) > 0
            and status.get("priority_pages_failed", 0) == 0):
        return "covered"
    if (status.get("sitemap_entry_count", 0) == 0
            and status.get("priority_pages_checked", 0) == 0):
        return "blocked"
    return "partial"


def build_pdps_catalogue(companies, bank_status, catalogue_inputs,
                         store, history, detected_at):
    """data/pdps.json content: per-bank PDP catalogue for the
    ChannelLens-style side-by-side comparison view.

    catalogue_inputs[company_id] = {"priority": [(url, page_type)],
    "pdps": discover_pdps() output, "catalogue_cap": int}. Priority
    pages are always listed first (even for blocked banks, with null
    title/last_checked, so the UI can show them as blocked with a
    link), then discovered PDPs in category-importance order, capped
    per company with total_pdp_count/truncated kept honest. Titles
    and last_checked_at come from snapshot index metadata (falling
    back to the snapshot file's title for older snapshots);
    last_change_at/change_count_30d come from the merged history."""
    change_stats = {}
    cutoff_30d = detected_at - timedelta(days=30)
    for rec in history:
        key = (rec.get("company_id"), rec.get("url"))
        when = _parse_ts(rec.get("detected_at"))
        stats = change_stats.setdefault(
            key, {"last_change_at": None, "change_count_30d": 0})
        if (stats["last_change_at"] is None
                or when > _parse_ts(stats["last_change_at"])):
            stats["last_change_at"] = rec["detected_at"]
        if when >= cutoff_30d:
            stats["change_count_30d"] += 1

    out = {}
    for company in companies:
        if not company.get("enabled", True):
            continue
        cid = company["id"]
        inputs = catalogue_inputs.get(cid, {})
        cap = int(inputs.get("catalogue_cap", DEFAULT_CATALOGUE_CAP))
        index = store.load_index(cid)
        entries, seen = [], set()
        # Priority first; if a priority page is also a discovered PDP,
        # keep the PDP category so the comparison view groups it with
        # its product peers.
        pdp_category = {url: page_type
                        for url, page_type, _ in inputs.get("pdps", [])}
        ordered = [(url, pdp_category.get(url, page_type), True)
                   for url, page_type in inputs.get("priority", [])]
        ordered += [(url, page_type, False)
                    for url, page_type, _ in inputs.get("pdps", [])]
        for url, category, is_priority in ordered:
            key = url.split("#")[0].rstrip("/").lower()
            if key in seen:
                continue
            seen.add(key)
            meta = index.get(url) or {}
            title = meta.get("title") or None
            if title is None and meta:
                # Snapshot from before titles were kept in the index.
                snap, _ = store.load_page(cid, url)
                title = (snap or {}).get("title") or None
            stats = change_stats.get((cid, url), {})
            entries.append({
                "url": url,
                "category": category,
                "title": title,
                "is_priority": is_priority,
                "last_checked_at": meta.get("last_checked_at"),
                "last_change_at": stats.get("last_change_at"),
                "change_count_30d": stats.get("change_count_30d", 0),
            })
        out[cid] = {
            "company": company["name"],
            "is_my_company": bool(company.get("is_my_company")),
            "coverage_status": coverage_status(bank_status.get(cid, {})),
            "total_pdp_count": len(entries),
            "truncated": len(entries) > cap,
            "pdps": entries[:cap],
        }
    return {"schema_version": SCHEMA_VERSION,
            "generated_at": iso(detected_at),
            "companies": out}


# ------------------------------------------------------------------- fetching
class FetchError(Exception):
    def __init__(self, url, reason, status=None):
        super().__init__(f"{url}: {reason}")
        self.url, self.reason, self.status = url, reason, status


class HttpFetcher:
    """Live fetcher for GitHub Actions. Robots respected, per-host delay,
    redirect target recorded. Raises FetchError — never crashes a run."""

    def __init__(self, delay=FETCH_DELAY_SEC):
        self.delay = delay
        self._robots = {}
        self._last_hit = {}

    def _throttle(self, host):
        wait = self.delay - (time.monotonic() - self._last_hit.get(host, 0))
        if wait > 0:
            time.sleep(wait)
        self._last_hit[host] = time.monotonic()

    def _robots_parser(self, base):
        if base not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            rp.set_url(base + "/robots.txt")
            try:
                self._throttle(urlparse(base).netloc)
                rp.read()
            except Exception:
                pass  # unreachable robots.txt => treat as allow-all
            self._robots[base] = rp
        return self._robots[base]

    def robots_allows(self, url):
        p = urlparse(url)
        rp = self._robots_parser(f"{p.scheme}://{p.netloc}")
        return rp.can_fetch(USER_AGENT, url)

    def discover_sitemaps(self, website):
        """Read Sitemap: lines from robots.txt (for banks with no
        verified sitemap URL in config). Returns [] on any failure."""
        p = urlparse(website)
        base = f"{p.scheme}://{p.netloc}"
        try:
            self._throttle(p.netloc)
            req = urllib.request.Request(base + "/robots.txt",
                                         headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SEC) as r:
                text = r.read().decode("utf-8", "ignore")
        except Exception:
            return []
        return re.findall(r"(?im)^\s*sitemap:\s*(\S+)", text)

    def fetch(self, url):
        """Returns {final_url, status, content_type, body(bytes)}."""
        if not self.robots_allows(url):
            raise FetchError(url, "robots.txt disallows this URL")
        self._throttle(urlparse(url).netloc)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SEC) as r:
                return {
                    "final_url": r.geturl(),
                    "status": r.status,
                    "content_type": r.headers.get_content_type(),
                    "body": r.read(),
                }
        except urllib.error.HTTPError as e:
            raise FetchError(url, f"HTTP {e.code} {e.reason}", e.code)
        except Exception as e:  # DNS, TLS, timeout, reset, ...
            raise FetchError(url, f"{type(e).__name__}: {e}")


def body_text(result) -> str:
    return result["body"].decode("utf-8", "ignore")


# ------------------------------------------------------------------ snapshots
class SnapshotStore:
    """data/snapshots/<company_id>/sitemap.json and pages/<hash>.json,
    with pages/index.json mapping URL -> file + last-checked metadata."""

    def __init__(self, data_dir: Path):
        self.root = data_dir / "snapshots"
        self.root.mkdir(parents=True, exist_ok=True)

    def _company_dir(self, company_id):
        d = self.root / company_id
        (d / "pages").mkdir(parents=True, exist_ok=True)
        return d

    def load_sitemap(self, company_id):
        f = self._company_dir(company_id) / "sitemap.json"
        if f.exists():
            return json.loads(f.read_text()).get("entries")
        return None

    def save_sitemap(self, company_id, entries, checked_at):
        f = self._company_dir(company_id) / "sitemap.json"
        f.write_text(json.dumps(
            {"checked_at": iso(checked_at), "count": len(entries),
             "entries": entries}, indent=1, sort_keys=True))

    def _index_path(self, company_id):
        return self._company_dir(company_id) / "pages" / "index.json"

    def load_index(self, company_id):
        f = self._index_path(company_id)
        return json.loads(f.read_text()) if f.exists() else {}

    def save_index(self, company_id, index):
        self._index_path(company_id).write_text(
            json.dumps(index, indent=1, sort_keys=True))

    def load_page(self, company_id, url):
        index = self.load_index(company_id)
        meta = index.get(url)
        if not meta:
            return None, None
        f = self._company_dir(company_id) / "pages" / meta["file"]
        snap = json.loads(f.read_text()) if f.exists() else None
        return snap, meta

    def save_page(self, company_id, url, snap, meta):
        fname = stable_id(url) + ".json"
        f = self._company_dir(company_id) / "pages" / fname
        f.write_text(json.dumps(snap, indent=1, sort_keys=True))
        index = self.load_index(company_id)
        index[url] = {**meta, "file": fname}
        self.save_index(company_id, index)


# ---------------------------------------------------------------------- run
def is_bot_wall(url) -> bool:
    """True if a URL is a bot-wall/challenge page, not bank content."""
    if not url:
        return False
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if any(host == h or host.endswith("." + h) for h in BOT_WALL_HOSTS):
        return True
    path = parsed.path.lower()
    return any(word in path for word in BOT_WALL_PATH_WORDS) \
        and "validate" in host


def _normalized_url(url) -> str:
    """Scheme/host/path only — query strings carry per-request tokens
    (bot walls, tracking) and must not look like redirect changes."""
    parsed = urlparse(url or "")
    return f"{parsed.scheme}://{(parsed.hostname or '').lower()}" \
           f"{parsed.path.rstrip('/')}"


def clean_history_records(records):
    """Drop known feed-noise classes from rolling history.

    Deterministic and auditable — a record is removed only if it is
    one of:
    - a sitemap-lastmod record (lastmod alone is not a change; the
      deep diff is the record),
    - a bot-wall "redirect changed" record (summary/after points at
      a challenge host; the page was never read),
    - part of a bulk sitemap-new batch for one bank on one day
      (> BULK_SITEMAP_CHANGE_LIMIT: a sitemap expansion listing
      pre-existing pages, not launches),
    - a bot-wall stub page read as content (title_after is a
      challenge title, e.g. SBI "Request Rejected"),
    - a diff whose every before/after line is volatile (date stamp,
      view/interest counter) — the product did not change.
    Everything else — real content/rate/offer diffs, single fresh
    new pages, removals — is kept untouched.
    Returns (kept, removed_count).
    """
    batch_sizes = {}
    for rec in records:
        if rec.get("source_layer") == "sitemap-new":
            key = (rec.get("company_id"),
                   str(rec.get("detected_at", ""))[:10])
            batch_sizes[key] = batch_sizes.get(key, 0) + 1
    kept, removed = [], 0
    for rec in records:
        layer = rec.get("source_layer")
        blob = " ".join([str(rec.get("summary", ""))] +
                        [str(x) for x in rec.get("after", [])] +
                        [str(x) for x in rec.get("before", [])])
        if layer == "sitemap-lastmod":
            removed += 1
        elif rec.get("category") == "Redirect changed" and \
                any(h in blob for h in BOT_WALL_HOSTS):
            removed += 1
        elif layer == "sitemap-new" and batch_sizes.get(
                (rec.get("company_id"),
                 str(rec.get("detected_at", ""))[:10]), 0) \
                > BULK_SITEMAP_CHANGE_LIMIT:
            removed += 1
        elif is_bot_wall_title(rec.get("title_after")):
            removed += 1
        elif (rec.get("before") or rec.get("after")) and all(
                is_volatile_line(x)
                for x in list(rec.get("before") or [])
                + list(rec.get("after") or [])):
            removed += 1
        else:
            kept.append(rec)
    return kept, removed


def deep_diff_url(company, page_type, url, layer, fetcher, store,
                  detected_at, alerts):
    """Fetch + diff one page. Returns (record_or_None, ok_bool).
    First sighting = baseline snapshot, no record. Failures and
    redirect-target changes become alerts; a redirect change also
    emits a feed record so the team sees tracking break."""
    old_snap, old_meta = store.load_page(company["id"], url)
    try:
        result = fetcher.fetch(url)
    except FetchError as e:
        failures = (old_meta or {}).get("consecutive_failures", 0) + 1
        alerts.append({
            "company_id": company["id"], "company": company["name"],
            "type": "fetch_failure", "url": url, "reason": e.reason,
            "http_status": e.status,
            "consecutive_failures": failures,
            "detected_at": iso(detected_at),
        })
        if old_meta:  # keep last good snapshot, just bump failure count
            store.save_page(company["id"], url, old_snap,
                            {**old_meta, "consecutive_failures": failures,
                             "last_checked_at": iso(detected_at)})
        return None, False

    final_url = result["final_url"]
    if is_bot_wall(final_url):
        # The bank's bot wall answered, not the page. Record a fetch
        # failure (honest coverage), never a feed change, and never
        # let challenge-page content become the snapshot baseline.
        failures = (old_meta or {}).get("consecutive_failures", 0) + 1
        alerts.append({
            "company_id": company["id"], "company": company["name"],
            "type": "fetch_failure", "url": url,
            "reason": "Bot wall / challenge page instead of content",
            "http_status": result.get("status"),
            "consecutive_failures": failures,
            "detected_at": iso(detected_at),
        })
        if old_meta and not is_bot_wall(old_meta.get("final_url")):
            store.save_page(company["id"], url, old_snap,
                            {**old_meta, "consecutive_failures": failures,
                             "last_checked_at": iso(detected_at)})
        return None, False
    if old_meta and is_bot_wall(old_meta.get("final_url")):
        # Previous snapshot is bot-wall content saved before this
        # guard existed — it is not a baseline. Re-baseline silently.
        old_snap, old_meta = None, None
    is_pdf = (result["content_type"] == "application/pdf"
              or url.lower().split("?")[0].endswith(".pdf"))
    if is_pdf:
        digest = hashlib.sha256(result["body"]).hexdigest()[:16]
        snap = {"title": "", "meta_description": "", "headings": [],
                "ctas": [], "lines": [], "hash": digest, "pdf": True}
    else:
        snap = extract(body_text(result))
    if is_bot_wall_title(snap.get("title")):
        # Bot-check stub at the page's own URL: a fetch failure,
        # never a feed change, and never the snapshot baseline.
        failures = (old_meta or {}).get("consecutive_failures", 0) + 1
        alerts.append({
            "company_id": company["id"], "company": company["name"],
            "type": "fetch_failure", "url": url,
            "reason": "Bot wall / challenge page instead of content",
            "http_status": result.get("status"),
            "consecutive_failures": failures,
            "detected_at": iso(detected_at),
        })
        if old_meta:
            store.save_page(company["id"], url, old_snap,
                            {**old_meta, "consecutive_failures": failures,
                             "last_checked_at": iso(detected_at)})
        return None, False

    record = None
    if old_snap is not None:
        if old_meta and old_meta.get("final_url") and \
                _normalized_url(old_meta["final_url"]) != \
                _normalized_url(final_url):
            record = make_record(
                company, page_type, url, layer, "Redirect changed",
                "Medium",
                f"Page now redirects to {_normalized_url(final_url)} "
                f"(was {_normalized_url(old_meta['final_url'])})",
                [_normalized_url(old_meta["final_url"])],
                [_normalized_url(final_url)], detected_at)
            alerts.append({
                "company_id": company["id"], "company": company["name"],
                "type": "redirect_changed", "url": url,
                "reason": f"{_normalized_url(old_meta['final_url'])} -> "
                          f"{_normalized_url(final_url)}",
                "detected_at": iso(detected_at)})
        elif is_pdf and old_snap["hash"] != snap["hash"]:
            record = make_record(
                company, page_type, url, layer, "Rates document updated",
                "High", "Tracked PDF document changed (likely new rates)",
                [], [url], detected_at)
        else:
            record = diff_page(company, page_type, url, old_snap, snap,
                               layer, detected_at)
    # Title lives in the snapshot (extract) and is mirrored into the
    # index metadata so pdps.json can list it without extra fetches
    # or reading every snapshot file. PDFs have no title -> None.
    store.save_page(company["id"], url, snap, {
        "page_type": page_type, "final_url": final_url,
        "title": snap.get("title") or None,
        "last_checked_at": iso(detected_at), "consecutive_failures": 0,
        "baseline": old_snap is None,
    })
    return record, True


def fetch_sitemap_entries(company, fetcher, alerts, detected_at):
    """All sitemap entries for a company (index expanded, depth 2).
    Returns (entries_or_None, sitemap_urls_used, complete_bool).
    complete=False when any child sitemap failed or a safety cap
    truncated the inventory: a partial inventory must never be
    diffed against the stored one (it would fake mass removals,
    then mass "new pages" when the fetch recovers) nor overwrite it.
    """
    urls = list(company.get("sitemaps") or [])
    if not urls and company.get("website"):
        urls = fetcher.discover_sitemaps(company["website"]) \
            if hasattr(fetcher, "discover_sitemaps") else []
    entries, used, queue = {}, [], [(u, 0) for u in urls]
    complete = True
    while queue and len(used) < MAX_SITEMAP_CHILDREN:
        sm_url, depth = queue.pop(0)
        try:
            result = fetcher.fetch(sm_url)
            if is_bot_wall(result["final_url"]):
                raise FetchError(sm_url, "Bot wall / challenge page "
                                         "instead of sitemap")
            found, children = parse_sitemap(body_text(result))
        except Exception as e:
            complete = False
            reason = e.reason if isinstance(e, FetchError) else str(e)
            alerts.append({
                "company_id": company["id"], "company": company["name"],
                "type": "sitemap_failure", "url": sm_url,
                "reason": reason, "detected_at": iso(detected_at)})
            continue
        used.append(sm_url)
        entries.update(found)
        if depth < 2:
            queue.extend((c, depth + 1) for c in children)
        if len(entries) >= MAX_SITEMAP_ENTRIES:
            complete = False
            break
    if queue:
        complete = False
    return (entries if used else None), used, complete and bool(used)


def run(config, data_dir: Path, fetcher, detected_at=None):
    detected_at = detected_at or now_utc()
    data_dir.mkdir(parents=True, exist_ok=True)
    store = SnapshotStore(data_dir)
    rotation_day = detected_at.astimezone(IST).weekday()  # Mon=0..Sun=6
    global_settings = pdp_settings(config)

    new_records, alerts, bank_status = [], [], {}
    catalogue_inputs = {}

    for company in config["companies"]:
        if not company.get("enabled", True):
            continue
        status = {"company": company["name"],
                  "is_my_company": bool(company.get("is_my_company")),
                  "sitemap_urls": [], "sitemap_entry_count": 0,
                  "priority_pages_configured": 0,
                  "priority_pages_checked": 0,
                  "priority_pages_failed": 0,
                  "rotation_pages_checked": 0,
                  "pdp_count": 0, "pdp_checked": 0,
                  "pdp_attempted": 0, "pdp_failed": 0,
                  "pdp_daily_cap": 0, "pdp_rotation_cycle_days": None,
                  "changes_found": 0, "baseline_run": False,
                  "sitemap_complete": False,
                  "new_pages_silenced": 0,
                  "removed_pages_silenced": 0,
                  "bulk_sitemap_rebaseline": False,
                  "missing_slots": company.get("missing_slots", [])}
        bank_status[company["id"]] = status
        settings = pdp_settings(config, company)
        status["pdp_daily_cap"] = settings["daily_cap"]
        # Catalogue inputs start with configured priority pages so
        # even a fully blocked bank lists them in pdps.json.
        catalogue_inputs[company["id"]] = {
            "priority": [(p["url"], p["page_type"])
                         for p in company.get("priority_pages", [])
                         if p.get("enabled", True) and p.get("url")],
            "pdps": [],
            "catalogue_cap": settings["catalogue_cap"],
        }
        try:
            # Layer 1: sitemap watch
            entries, used, complete = fetch_sitemap_entries(
                company, fetcher, alerts, detected_at)
            status["sitemap_urls"] = used
            status["sitemap_complete"] = complete
            queue = []
            if entries is not None:
                status["sitemap_entry_count"] = len(entries)
                old_entries = store.load_sitemap(company["id"])
                if old_entries is None:
                    status["baseline_run"] = True
                    if complete:
                        store.save_sitemap(company["id"], entries,
                                           detected_at)
                elif not complete:
                    # Partial inventory: pages found are still real
                    # (discovery/deep diff below uses them), but
                    # diffing or overwriting the stored inventory
                    # would fake mass removals/new pages.
                    alerts.append({
                        "company_id": company["id"],
                        "company": company["name"],
                        "type": "sitemap_incomplete", "url": "",
                        "reason": "Sitemap fetch incomplete; inventory "
                                  "diff skipped this run",
                        "detected_at": iso(detected_at)})
                else:
                    stats = {}
                    recs, queue = diff_sitemap(
                        company, old_entries, entries, detected_at,
                        settings, stats=stats)
                    status.update(stats)
                    new_records.extend(recs)
                    status["changes_found"] += len(recs)
                    store.save_sitemap(company["id"], entries,
                                       detected_at)
            else:
                alerts.append({
                    "company_id": company["id"], "company": company["name"],
                    "type": "no_sitemap", "url": company.get("website", ""),
                    "reason": "No sitemap configured or discoverable; "
                              "PDP discovery inactive for this bank "
                              "(priority pages only)",
                    "detected_at": iso(detected_at)})

            # Layer 2: priority pages (enabled + verified URL only)
            priority = [p for p in company.get("priority_pages", [])
                        if p.get("enabled", True) and p.get("url")]
            status["priority_pages_configured"] = len(priority)
            priority_urls = {p["url"] for p in priority}
            for page in priority:
                rec, ok = deep_diff_url(
                    company, page["page_type"], page["url"], "priority",
                    fetcher, store, detected_at, alerts)
                status["priority_pages_checked" if ok
                       else "priority_pages_failed"] += 1
                if rec:
                    new_records.append(rec)
                    status["changes_found"] += 1

            # Layers 2b/3: discovered PDPs within the daily cap.
            # Priority pages above always run; they consume cap first.
            pdps = discover_pdps(entries, settings) if entries else []
            catalogue_inputs[company["id"]]["pdps"] = pdps
            status["pdp_count"] = len(pdps)
            slots = max(0, settings["daily_cap"] - len(priority))
            status["pdp_rotation_cycle_days"] = pdp_cycle_days(
                len(pdps), slots)
            queue = [(u, t) for u, t in queue if u not in priority_urls]
            for url, page_type, layer in select_pdps(
                    pdps, slots, rotation_day, detected_at, queue):
                if url in priority_urls:
                    continue
                rec, ok = deep_diff_url(
                    company, page_type, url, layer, fetcher, store,
                    detected_at, alerts)
                status["pdp_attempted"] += 1
                if ok:
                    status["pdp_checked"] += 1
                    if layer == "rotation":
                        status["rotation_pages_checked"] += 1
                else:
                    status["pdp_failed"] += 1
                if rec:
                    new_records.append(rec)
                    status["changes_found"] += 1
        except Exception as e:  # one bank must never crash the run
            alerts.append({
                "company_id": company["id"], "company": company["name"],
                "type": "company_error", "url": "",
                "reason": f"{type(e).__name__}: {e}",
                "detected_at": iso(detected_at)})
            print(f"WARN {company['name']}: {e}", file=sys.stderr)

    # Merge into rolling history, dedupe by id, prune > HISTORY_DAYS
    changes_path = data_dir / "changes.json"
    history = []
    if changes_path.exists():
        try:
            history = json.loads(changes_path.read_text()).get("changes", [])
        except Exception:
            history = []
    # Self-clean known noise classes already in history (bot-wall
    # redirects, lastmod-only records, bulk first-discovery batches)
    # so the feed the team sees is real changes only. See
    # clean_history_records for the exact, auditable rules.
    history, history_cleaned = clean_history_records(history)
    by_id = {c["id"]: c for c in history}
    for rec in new_records:
        by_id.setdefault(rec["id"], rec)
    cutoff = detected_at - timedelta(days=HISTORY_DAYS)
    merged = [c for c in by_id.values()
              if _parse_ts(c.get("detected_at")) >= cutoff]
    merged.sort(key=lambda c: c["detected_at"], reverse=True)
    changes_path.write_text(json.dumps({
        "schema_version": SCHEMA_VERSION,
        "generated_at": iso(detected_at),
        "history_days": HISTORY_DAYS,
        "change_count": len(merged),
        "changes": merged,
    }, indent=1))

    catalogue = build_pdps_catalogue(
        config["companies"], bank_status, catalogue_inputs, store,
        merged, detected_at)
    (data_dir / "pdps.json").write_text(json.dumps(catalogue, indent=1))

    alerts = cap_alerts(alerts, global_settings["alert_cap"])
    meta = {
        "schema_version": SCHEMA_VERSION,
        "last_run_at": iso(detected_at),
        "last_run_ist": detected_at.astimezone(IST).strftime(
            "%Y-%m-%d %H:%M IST"),
        "rotation_day": rotation_day,
        "new_changes_this_run": len(new_records),
        "total_changes_in_history": len(merged),
        "history_noise_records_cleaned": history_cleaned,
        "companies": bank_status,
        "alerts": alerts,
    }
    (data_dir / "meta.json").write_text(json.dumps(meta, indent=1))
    print(f"Run complete: {len(new_records)} new change(s), "
          f"{len(alerts)} alert(s), {len(merged)} in {HISTORY_DAYS}-day "
          f"history.")
    return meta


def _parse_ts(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


def main(argv=None):
    ap = argparse.ArgumentParser(description="RivalLens engine checker")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--data-dir", default="data")
    args = ap.parse_args(argv)
    config = json.loads(Path(args.config).read_text())
    run(config, Path(args.data_dir), HttpFetcher())
    return 0


if __name__ == "__main__":
    sys.exit(main())
