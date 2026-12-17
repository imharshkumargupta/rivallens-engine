#!/usr/bin/env python3
"""
RivalLens engine — scheduled competitor page change checker.

AI Studio is the frontend; this repo is only the engine. A daily GitHub
Actions run executes this script, which:

  Layer 1  Sitemap watch (whole site): new / removed URLs and lastmod
           moves, categorised by URL pattern; DA-relevant new pages are
           queued for a deep diff in the same run.
  Layer 2  Deep diff on priority pages (Homepage / Savings / Credit
           Cards / Personal Loan / FD Rates / Offers where verified).
  Layer 3  Weekly rotation: remaining DA-relevant sitemap URLs are
           split into 7 deterministic daily batches and deep-diffed, so
           every DA page is checked at least weekly.

Output (committed back to the repo, fetched by the AI Studio app):
  data/changes.json   rolling 90-day change history
  data/meta.json      last run, per-bank coverage/status, alerts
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
CATEGORY_PATTERNS = [
    ("Credit Cards", r"credit[-_ ]?card"),
    ("Personal Loan", r"personal[-_ ]?loan"),
    ("Savings Account", r"saving"),
    ("FD / Deposits", r"fixed[-_ ]?deposit|/fd[-/]|deposit"),
    ("Offers", r"offer|campaign|deal"),
    ("Blog / Content", r"blog|article|insights|finfirst"),
    ("Rates", r"interest[-_ ]?rate|/rates"),
    ("Loans (other)", r"loan"),
    ("Cards (other)", r"card"),
]
DA_RELEVANT = {"Credit Cards", "Personal Loan", "Savings Account",
               "FD / Deposits", "Offers", "Rates",
               "Loans (other)", "Cards (other)"}


def categorise_url(url: str) -> str:
    low = url.lower()
    for name, pat in CATEGORY_PATTERNS:
        if re.search(pat, low):
            return name
    return "Other"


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


def diff_sitemap(company, old: dict, new: dict, detected_at):
    """Returns (records, deep_diff_queue [(url, page_type)])."""
    records, queue = [], []
    for url in sorted(set(new) - set(old)):
        cat = categorise_url(url)
        da = cat in DA_RELEVANT
        records.append(make_record(
            company, cat, url, "sitemap-new", "New page",
            "High" if da else "Low",
            f"New {cat} page appeared in sitemap",
            [], [url], detected_at, extra={"da_relevant": da}))
        if da:
            queue.append((url, cat))
    for url in sorted(set(old) - set(new)):
        cat = categorise_url(url)
        da = cat in DA_RELEVANT
        records.append(make_record(
            company, cat, url, "sitemap-removed", "Page removed",
            "Medium" if da else "Low",
            f"{cat} page removed from sitemap (may be retired/redirected)",
            [url], [], detected_at, extra={"da_relevant": da}))
    for url in sorted(set(old) & set(new)):
        if old[url] and new[url] and old[url] != new[url]:
            cat = categorise_url(url)
            if cat in DA_RELEVANT:
                records.append(make_record(
                    company, cat, url, "sitemap-lastmod",
                    "Page updated (lastmod)", "Medium",
                    f"Sitemap lastmod moved {old[url]} -> {new[url]}; "
                    "queued for deep diff",
                    [old[url]], [new[url]], detected_at,
                    extra={"da_relevant": True}))
                queue.append((url, cat))
    return records, queue


def rotation_bucket(url: str) -> int:
    """Deterministic 0-6 bucket so each URL is deep-diffed one day/week."""
    return int(hashlib.sha256(url.encode()).hexdigest()[:8], 16) % 7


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
    is_pdf = (result["content_type"] == "application/pdf"
              or url.lower().split("?")[0].endswith(".pdf"))
    if is_pdf:
        digest = hashlib.sha256(result["body"]).hexdigest()[:16]
        snap = {"title": "", "meta_description": "", "headings": [],
                "ctas": [], "lines": [], "hash": digest, "pdf": True}
    else:
        snap = extract(body_text(result))

    record = None
    if old_snap is not None:
        if old_meta and old_meta.get("final_url") not in (None, final_url):
            record = make_record(
                company, page_type, url, layer, "Redirect changed",
                "Medium",
                f"Page now redirects to {final_url} "
                f"(was {old_meta['final_url']}); tracking target moved",
                [old_meta["final_url"]], [final_url], detected_at)
            alerts.append({
                "company_id": company["id"], "company": company["name"],
                "type": "redirect_changed", "url": url,
                "reason": f"{old_meta['final_url']} -> {final_url}",
                "detected_at": iso(detected_at)})
        elif is_pdf and old_snap["hash"] != snap["hash"]:
            record = make_record(
                company, page_type, url, layer, "Rates document updated",
                "High", "Tracked PDF document changed (likely new rates)",
                [], [url], detected_at)
        else:
            record = diff_page(company, page_type, url, old_snap, snap,
                               layer, detected_at)
    store.save_page(company["id"], url, snap, {
        "page_type": page_type, "final_url": final_url,
        "last_checked_at": iso(detected_at), "consecutive_failures": 0,
        "baseline": old_snap is None,
    })
    return record, True


def fetch_sitemap_entries(company, fetcher, alerts, detected_at):
    """All sitemap entries for a company (index expanded, depth 2).
    Returns (entries_or_None, sitemap_urls_used)."""
    urls = list(company.get("sitemaps") or [])
    if not urls and company.get("website"):
        urls = fetcher.discover_sitemaps(company["website"]) \
            if hasattr(fetcher, "discover_sitemaps") else []
    entries, used, queue = {}, [], [(u, 0) for u in urls]
    while queue and len(used) < MAX_SITEMAP_CHILDREN:
        sm_url, depth = queue.pop(0)
        try:
            result = fetcher.fetch(sm_url)
            found, children = parse_sitemap(body_text(result))
        except Exception as e:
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
            break
    return (entries if used else None), used


def run(config, data_dir: Path, fetcher, detected_at=None):
    detected_at = detected_at or now_utc()
    data_dir.mkdir(parents=True, exist_ok=True)
    store = SnapshotStore(data_dir)
    rotation_day = detected_at.astimezone(IST).weekday()  # Mon=0..Sun=6
    rotation_cap = config.get("rotation_cap_per_company", 80)
    deep_cap = config.get("deep_diff_cap_per_company", 120)

    new_records, alerts, bank_status = [], [], {}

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
                  "changes_found": 0, "baseline_run": False,
                  "missing_slots": company.get("missing_slots", [])}
        bank_status[company["id"]] = status
        try:
            # Layer 1: sitemap watch
            entries, used = fetch_sitemap_entries(
                company, fetcher, alerts, detected_at)
            status["sitemap_urls"] = used
            queue = []
            if entries is not None:
                status["sitemap_entry_count"] = len(entries)
                old_entries = store.load_sitemap(company["id"])
                if old_entries is None:
                    status["baseline_run"] = True
                else:
                    recs, queue = diff_sitemap(
                        company, old_entries, entries, detected_at)
                    new_records.extend(recs)
                    status["changes_found"] += len(recs)
                store.save_sitemap(company["id"], entries, detected_at)
            else:
                alerts.append({
                    "company_id": company["id"], "company": company["name"],
                    "type": "no_sitemap", "url": company.get("website", ""),
                    "reason": "No sitemap configured or discoverable; "
                              "whole-site watch inactive for this bank",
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

            # Layer 1 queue: new / lastmod-moved DA pages, same run
            seen = set(priority_urls)
            deep_done = 0
            for url, cat in queue:
                if url in seen or deep_done >= deep_cap:
                    continue
                seen.add(url)
                deep_done += 1
                rec, _ = deep_diff_url(
                    company, cat, url, "sitemap-deep", fetcher, store,
                    detected_at, alerts)
                if rec:
                    new_records.append(rec)
                    status["changes_found"] += 1

            # Layer 3: weekly rotation over remaining DA-relevant URLs
            if entries:
                rotation = [u for u in sorted(entries)
                            if u not in seen
                            and categorise_url(u) in DA_RELEVANT
                            and rotation_bucket(u) == rotation_day]
                for url in rotation[:rotation_cap]:
                    rec, ok = deep_diff_url(
                        company, categorise_url(url), url, "rotation",
                        fetcher, store, detected_at, alerts)
                    if ok:
                        status["rotation_pages_checked"] += 1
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

    meta = {
        "schema_version": SCHEMA_VERSION,
        "last_run_at": iso(detected_at),
        "last_run_ist": detected_at.astimezone(IST).strftime(
            "%Y-%m-%d %H:%M IST"),
        "rotation_day": rotation_day,
        "new_changes_this_run": len(new_records),
        "total_changes_in_history": len(merged),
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
