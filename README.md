# RivalLens engine

Competitor page change monitoring for a Digital Acquisition team.
**This repo is only the engine.** The frontend is the RivalLens app in
Google AI Studio, which fetches the JSON data files from this repo.
AI Studio cannot run scheduled jobs, so the checking lives here.

## Whiteboard flow

Scope is **product pages (PDPs) only** (decided 17 Dec 2026: all-pages
coverage is not needed; PDPs are enough for now). Blog, branch/ATM,
careers, about/legal, FAQ/help, apply and login pages are out of scope
and never create change records.

```
GitHub Actions (free, nightly 23:07 IST + manual button; GitHub
        delayed the old 07:00 IST schedule by ~5.5h on 18-19 Dec,
        so the run starts the night before)
        │
        ▼
checker.py ── Layer 1: PDP discovery + sitemap watch (PDPs only)
        │       PDPs auto-discovered from each bank's sitemap by URL
        │       pattern (config.json "pdp": cards, loans, savings /
        │       current accounts, FD/RD, rates & charges, offers,
        │       FASTag, insurance, investments, NRI, forex …).
        │       Only a genuinely new product page surfaces (High).
        │       First-discovery pages (old lastmod, or a bulk batch
        │       from a sitemap expansion) baseline silently; a moved
        │       lastmod only queues a deep diff, never a feed record.
        │       Non-PDP sitemap churn is ignored.
        ├── Layer 2: daily deep diff, capped
        │       configured priority pages first (always, daily),
        │       then PDPs by category importance, up to
        │       150 deep diffs/company/day in total. New and
        │       lastmod-moved PDPs jump the queue the same run.
        └── Layer 3: PDP overflow rotation
                PDPs beyond the daily cap are split into 7 balanced
                weekday buckets — every PDP deep-diffed at least
                weekly while PDP count <= ~7x the daily slots
                (meta.json reports pdp_rotation_cycle_days)
        │
        ▼  commits results back to this repo
data/changes.json   rolling 90-day change history  ──┐
data/meta.json      last run, per-bank status, alerts ├─► AI Studio app
data/pdps.json      PDP catalogue per bank (url,       │   fetches these
                    category, title, last change)     │
data/snapshots/     last snapshot per page           ──┘
```

Classification is rule-based (rate % change → High, new offer language
→ High, CTA/headline change → Medium …). No API key, no AI cost.
Noise (dates, cookie banners, rotating promos, nav/footer) is stripped
before diffing. Public pages only; `robots.txt` respected; 2-second
gap per host; honest User-Agent (`RivalLensBot/1.0`).

## ⚠️ This repo must be PUBLIC

The AI Studio frontend fetches `data/changes.json`, `data/meta.json`
and `data/pdps.json` (the per-bank product-page catalogue behind the
side-by-side comparison view; see `FRONTEND-CONTRACT.md`)
from the repo's raw URL with no login. That only works if the repo is
public (a private repo would need a GitHub token embedded in the
frontend, which anyone could extract — never do that).

What public means here: anyone can see the checker code, the list of
tracked public competitor pages, and the change history of **public**
bank web pages. There is no internal/company data in this repo, no
credentials, and no secrets. Do not add any. If that trade-off is not
acceptable, the frontend needs a different data route (e.g. a hosted
backend) — do not just flip the repo to private, the app will silently
stop getting data.

## Zero cost

GitHub Actions on a public repo is free with unlimited minutes; this
job runs a few minutes a day (longer on the first PDP run, which
baselines up to 150 pages/bank). Storage is JSON in the repo. No
database, no hosting bill, no API keys. The only "cost" is
politeness: at most ~150 page fetches/bank/day plus sitemaps, with a
2-second gap per host.

## Adding a company or page

Edit `config.json` — no code change needed.

- **New company:** add one object to `companies[]` with a unique `id`,
  `name`, `website`, `sitemaps` (XML sitemap URLs; leave `[]` to try
  `robots.txt` discovery), `priority_pages`, and `missing_slots`.
  Set `is_my_company: true` on exactly one company.
- **New page:** add `{page_type, url, enabled: true}` to that
  company's `priority_pages`. Only add URLs you have verified exist —
  never guess a URL. Unverified/proxy URLs go in with
  `enabled: false` and a note in `verified`, so the gap stays visible.
- **Missing coverage:** list page types with no verified URL in
  `missing_slots`. The frontend shows these honestly instead of
  pretending coverage is complete. PDP discovery may still cover the
  product via sitemap even when no priority URL is curated.
- **PDP patterns/caps:** edit the `pdp` section of `config.json`
  (include patterns ordered by importance, exclude patterns always
  win, `daily_cap_per_company`, `alert_cap_per_company`). New banks
  inherit these; a company may override any key with its own `pdp`
  object. No code change needed.

The first run after adding a company/page establishes a baseline
snapshot and reports no change for it. Changes appear from the next
run onward. That is correct behaviour.

## Running manually

- GitHub: Actions tab → "RivalLens daily check" → Run workflow.
- Locally: `python3 checker.py --config config.json --data-dir data`
  (stdlib only, Python 3.10+). This fetches live bank pages — be
  polite, don't loop it.
- Tests (no network): `python3 -m unittest discover -s tests -v`

## Known limits (read before trusting the feed)

1. **Bot protection is the big unknown.** Banks run WAFs and GitHub
   Actions uses datacenter IPs. Expect 1–3 banks to block or challenge
   automated fetches. The checker records this per bank in
   `data/meta.json` (`alerts`, `priority_pages_failed`) and keeps
   going — a blocked bank shows as blocked, never as "no changes".
   Fallbacks per bank: priority-pages-only watch, fewer pages, manual
   URL curation. Blocked banks stay blocked — no bypass attempts.
2. **`lastmod` is unreliable.** Some CMSs stamp every URL with the
   same date, some never update it. PDP deep diffs do not rely on it:
   PDPs within the daily cap are diffed every day, overflow PDPs at
   least weekly; priority and new-product-page changes surface the
   same day. A moved lastmod alone never becomes a feed record.
   Feed-noise guards (20 Dec 2026, after ICICI's sitemap expansion
   listed 148 pre-existing pages as "new" and Federal's bot wall
   faked 90 "redirect changed" records in one run): first-discovery
   pages with an old lastmod or in a bulk batch baseline silently,
   bot-wall/challenge redirects count as fetch failures (never
   changes, never snapshots), redirect comparison ignores query
   tokens, and a partial sitemap fetch skips the inventory diff.
   History self-cleans the same noise classes every run;
   `clean_history.py` applies the identical rules immediately.
3. **JS-rendered content is invisible.** The extractor reads server
   HTML. If a bank renders rates via JavaScript/API calls, the diff
   sees the shell only. Tracked PDFs are hash-checked instead
   ("Rates document updated"), which catches new rate sheets.
4. **Offers have no stable page** at any tracked bank (verified
   Dec 2026). Offers coverage comes from PDP discovery (new
   offer/campaign PDPs in the sitemap) + homepage diff.
5. **Coverage gaps are real.** Seed config has 23 enabled priority
   pages across 10 banks; SBI and Yes Bank are thinnest, and banks
   whose sitemap/robots block us (Kotak, AU, Yes on the first run)
   get priority-pages-only coverage at best — no PDP discovery.
   `meta.json` reports `pdp_count` / `pdp_checked` per bank so the
   gap is visible, never hidden. See also `missing_slots`.
8. **PDP patterns are URL heuristics.** A product page whose URL
   contains no product keyword will be missed until a pattern or a
   curated priority page covers it; a non-product page matching a
   keyword (and no exclusion) will be tracked. Tune patterns in
   `config.json` as banks' URL schemes are observed.
6. **GitHub cron drifts** by minutes and scheduled workflows pause
   after 60 days without repo activity — daily data commits keep it
   alive. Fine for a morning brief, not real-time alerting.
7. **False positives** from rotating banners/A-B tests will need
   per-bank noise tuning in the first 1–2 weeks. Importance levels
   keep the feed usable meanwhile.

## Data files

See [FRONTEND-CONTRACT.md](FRONTEND-CONTRACT.md) for the exact JSON
schema the AI Studio app consumes.
