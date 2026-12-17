# RivalLens engine

Competitor page change monitoring for a Digital Acquisition team.
**This repo is only the engine.** The frontend is the RivalLens app in
Google AI Studio, which fetches the JSON data files from this repo.
AI Studio cannot run scheduled jobs, so the checking lives here.

## Whiteboard flow

```
GitHub Actions (free, daily 07:00 IST + manual button)
        │
        ▼
checker.py ── Layer 1: sitemap watch (whole site)
        │       new / removed pages + lastmod moves, categorised
        │       (cards / loans / savings / FD / offers / blog …)
        ├── Layer 2: deep diff on priority pages
        │       Homepage, Savings, Credit Cards, Personal Loan,
        │       FD Rates (verified URLs only, see config.json)
        └── Layer 3: weekly rotation
                remaining DA-relevant pages deep-diffed in
                7 daily batches — every DA page checked weekly
        │
        ▼  commits results back to this repo
data/changes.json   rolling 90-day change history  ──┐
data/meta.json      last run, per-bank status, alerts ├─► AI Studio app
data/snapshots/     last snapshot per page           ──┘   fetches these
```

Classification is rule-based (rate % change → High, new offer language
→ High, CTA/headline change → Medium …). No API key, no AI cost.
Noise (dates, cookie banners, rotating promos, nav/footer) is stripped
before diffing. Public pages only; `robots.txt` respected; 2-second
gap per host; honest User-Agent (`RivalLensBot/1.0`).

## ⚠️ This repo must be PUBLIC

The AI Studio frontend fetches `data/changes.json` and `data/meta.json`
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
job runs a few minutes a day. Storage is JSON in the repo. No database,
no hosting bill, no API keys. The only "cost" is politeness: ~100
requests/day spread across 10 banks.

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
  pretending coverage is complete.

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
   Fallbacks per bank: sitemap-only watch, fewer pages, manual URL
   curation.
2. **`lastmod` is unreliable.** Some CMSs stamp every URL with the
   same date, some never update it. Layer 3 rotation exists for this:
   worst case a deep-page change surfaces within a week; priority and
   new-page changes surface the same day.
3. **JS-rendered content is invisible.** The extractor reads server
   HTML. If a bank renders rates via JavaScript/API calls, the diff
   sees the shell only. Tracked PDFs are hash-checked instead
   ("Rates document updated"), which catches new rate sheets.
4. **Offers have no stable page** at any tracked bank (verified
   Dec 2026). Offers coverage comes from sitemap watch (new
   offer/campaign URLs) + homepage diff.
5. **Coverage gaps are real.** Seed config has 23 enabled priority
   pages across 10 banks; SBI and Yes Bank are thinnest. See
   `missing_slots` per company in `config.json` / `meta.json`.
6. **GitHub cron drifts** by minutes and scheduled workflows pause
   after 60 days without repo activity — daily data commits keep it
   alive. Fine for a morning brief, not real-time alerting.
7. **False positives** from rotating banners/A-B tests will need
   per-bank noise tuning in the first 1–2 weeks. Importance levels
   keep the feed usable meanwhile.

## Data files

See [FRONTEND-CONTRACT.md](FRONTEND-CONTRACT.md) for the exact JSON
schema the AI Studio app consumes.
