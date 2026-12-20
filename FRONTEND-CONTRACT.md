# RivalLens frontend contract

How the Google AI Studio app consumes this engine's data. The app must
fetch **real data only** — when data is missing or stale, show that
honestly. Never fall back to demo/mock changes.

**Scope: product pages (PDPs) only** (decided 2026-12-17). The engine
auto-discovers PDPs from each bank's sitemap (cards, loans, accounts,
deposits, rates & charges, offers, FASTag, insurance, investments,
NRI, forex) and deep-diffs them daily within a per-bank cap, plus
configured priority pages. Blog/branch/ATM/careers/legal/FAQ/help/
apply/login pages are out of scope: their changes never appear in
`changes.json`, and "no changes" means no *product-page* changes.

## URLs to fetch

Replace `<OWNER>` and `<REPO>` with the GitHub owner and repo name
(e.g. `imharshkumargupta` / `rivallens-engine`):

```
https://raw.githubusercontent.com/<OWNER>/<REPO>/main/data/changes.json
https://raw.githubusercontent.com/<OWNER>/<REPO>/main/data/meta.json
https://raw.githubusercontent.com/<OWNER>/<REPO>/main/data/pdps.json
```

Notes:

- The repo must be **public** for these URLs to work without a token.
  Never embed a GitHub token in the frontend.
- raw.githubusercontent.com caches for ~5 minutes. Append a cache
  buster if needed: `?t=<current epoch minutes>`.
- Fetch `changes.json` + `meta.json` on app load; fetch `pdps.json`
  for the comparison view. `meta.json` is small; use it for the
  freshness banner and coverage display even if `changes.json` fails.

## data/changes.json

```jsonc
{
  "schema_version": 1,
  "generated_at": "2026-12-19T01:31:04Z",  // null before first run
  "history_days": 90,
  "change_count": 42,
  "changes": [ /* newest first */ ]
}
```

Each change record:

| Field | Type | Meaning |
|---|---|---|
| `id` | string | Stable unique ID. Dedupe / React key. |
| `company_id` | string | Config ID, e.g. `hdfc`, `idfc-first`. |
| `company` | string | Display name, e.g. `HDFC Bank`. |
| `is_my_company` | bool | True for IDFC FIRST (pin/filter "Mine"). |
| `page_type` | string | PDP category: `Credit Cards`, `Personal Loan`, `Savings Account`, `Current Account`, `FD / Deposits`, `Home Loan`, `Debit Cards`, `Rates & Charges`, `Offers`, `FASTag`, `Insurance`, `Investments / Mutual Funds`, `NRI Accounts`, … plus `Homepage` / `FD Rates` for configured priority pages |
| `url` | string | The page that changed. Link out to it. |
| `detected_at` | string | ISO 8601 UTC. **All time filtering uses this.** |
| `source_layer` | string | `priority` (configured page, daily deep diff), `sitemap-new` / `sitemap-removed` (PDP sitemap watch; `sitemap-lastmod` records are no longer emitted — a moved lastmod only queues a deep diff), `sitemap-deep` (PDP deep diff within daily cap, incl. new/lastmod PDPs same run), `rotation` (overflow PDP deep diff on its weekday bucket). |
| `category` | string | `Rate change`, `Offer change`, `Fee / eligibility change`, `CTA / journey change`, `Headline / positioning change`, `Content change`, `New page`, `Page removed`, `Redirect changed`, `Rates document updated`. |
| `importance` | string | `High` / `Medium` / `Low`. Default feed: hide Low. |
| `summary` | string | One-line rule-based summary. Show as-is. |
| `before` | string[] | Removed text lines (max 6), or `[old_url]`. May be empty. |
| `after` | string[] | Added text lines (max 6), or `[new_url]`. May be empty. |
| `title_before` / `title_after` | string | Only on deep-diff records. |
| `da_relevant` | bool | Only on sitemap records; always `true` now (only PDPs surface). Kept for compatibility. |
| `status` | string | Always `new` from the engine. Reviewed/owner state is frontend-local (localStorage) — the engine does not persist it. |

### Time-period filter (1 day / 7 days / 1 month)

Filter client-side on `detected_at`:

```js
const cutoff = Date.now() - days * 24 * 60 * 60 * 1000; // days = 1 | 7 | 30
const visible = changes.filter(c => Date.parse(c.detected_at) >= cutoff);
```

Default to **7 days**. History is kept for 90 days, so all three
periods always have data once the engine has run that long. Early on,
a period may legitimately be empty — show "No changes detected in
this period" (plus the last-run time), not demo data.

## data/meta.json

```jsonc
{
  "schema_version": 1,
  "last_run_at": "2026-12-19T01:31:04Z",   // null = engine never ran
  "last_run_ist": "2026-12-19 07:01 IST",  // display-ready
  "rotation_day": 4,                        // 0=Mon … 6=Sun
  "new_changes_this_run": 3,
  "total_changes_in_history": 42,
  "companies": {
    "hdfc": {
      "company": "HDFC Bank",
      "is_my_company": false,
      "sitemap_urls": ["http://hdfc.bank.in/sitemap.xml"],
      "sitemap_entry_count": 3638,
      "priority_pages_configured": 2,
      "priority_pages_checked": 2,
      "priority_pages_failed": 0,
      "rotation_pages_checked": 57,
      "pdp_count": 132,              // PDPs discovered in sitemap
      "pdp_checked": 118,            // PDPs successfully deep-diffed this run
      "pdp_attempted": 121,
      "pdp_failed": 3,
      "pdp_daily_cap": 150,          // deep-diff budget incl. priority pages
      "pdp_rotation_cycle_days": 1,  // 1 = every PDP daily; 7 = weekly; null = no PDPs
      "changes_found": 1,
      "baseline_run": false,
      "missing_slots": ["Offers (no stable hub)", "..."]
    }
    // … one entry per enabled company, keyed by company_id
  },
  "alerts": [
    {
      "company_id": "sbi", "company": "SBI",
      "type": "fetch_failure",       // fetch_failure | sitemap_failure
                                     // | no_sitemap | redirect_changed
                                     // | company_error
      "url": "https://sbi.bank.in/",
      "reason": "HTTP 403 Forbidden",
      "http_status": 403,            // fetch_failure only, may be null
      "consecutive_failures": 2,     // fetch_failure only
      "suppressed_count": 7,         // only on the capped-alerts summary entry
      "detected_at": "2026-12-19T01:31:04Z"
    }
  ]
}
```

## data/pdps.json — PDP catalogue for the comparison view

The organic/DA team wants to see how competitor product pages *look*,
not just change facts. `pdps.json` is the catalogue behind a
ChannelLens-style side-by-side comparison: pick a category, see one
column per bank with that bank's product pages in the category.

```jsonc
{
  "schema_version": 1,
  "generated_at": "2026-12-19T01:31:04Z",  // null before first run
  "companies": {
    "idfc-first": {
      "company": "IDFC FIRST Bank",
      "is_my_company": true,
      "coverage_status": "covered",   // covered | partial | blocked
      "total_pdp_count": 132,          // priority + discovered, deduped
      "truncated": false,              // true if list hit the cap (300)
      "pdps": [                        // priority first, then category importance
        {
          "url": "https://www.idfcfirst.bank.in/credit-card",
          "category": "Credit Cards",  // same vocabulary as page_type
          "title": "Credit Cards | IDFC FIRST Bank",  // <title> if fetched, else null
          "is_priority": true,
          "last_checked_at": "2026-12-19T01:31:04Z",  // ISO UTC or null
          "last_change_at": "2026-12-18T01:31:04Z",   // ISO UTC or null
          "change_count_30d": 2
        }
      ]
    }
    // … one entry per enabled company, keyed by company_id
  }
}
```

Rules and semantics:

- `coverage_status` uses the same rules as the Companies view:
  `covered` = sitemap read and no priority page failed; `blocked` =
  no sitemap and no priority page could be checked; else `partial`.
- Configured priority pages are listed even for blocked banks
  (`title: null`, `last_checked_at: null`) so the UI can show them
  as blocked with a link out — never hide a blocked bank's column.
- The list is capped per company (default 300, priority first, then
  category importance). If `truncated` is true, say "showing 300 of
  `total_pdp_count`" — don't imply the list is complete.
- `title` is the page `<title>` captured at last successful fetch;
  `null` means never fetched (blocked, overflow rotation not yet
  reached, or a PDF). Show the URL/category instead — never invent
  a title.
- `last_change_at` / `change_count_30d` derive from the 90-day
  change history in `changes.json`; `null`/`0` means no recorded
  change, which on a young baseline is expected, not proof the page
  never changes.

### Comparison view guidance

- Category selector first (Credit Cards, Personal Loan, Savings
  Account, … — derive the list from the data, ordered by the
  engine's category importance as they appear in `pdps`), then one
  column per bank, **IDFC FIRST (`is_my_company`) pinned first**.
  Each column lists that bank's PDPs in the selected category:
  title (or URL), priority badge, last checked, last change +
  30-day change count, link out to the live page.
- A bank with no PDPs in the category shows an honest empty column
  ("No Credit Cards pages discovered" / "Blocked — pages could not
  be checked" using `coverage_status`), not a missing column.
- **Thumbnails are best-effort and frontend-side.** The engine does
  not capture screenshots. The frontend may use a public screenshot
  service or the page's `og:image`, but must label thumbnails as
  previews that may be stale/blocked, degrade gracefully when they
  fail to load, and always link out to the live page as the source
  of truth. Never present a thumbnail as the engine's own capture.
- If `generated_at` is null, the catalogue has not been generated
  yet: show "Engine has not run yet" for the comparison view too.

## How the frontend must present this (honesty rules)

1. **Freshness banner, always visible:** "Last checked:
   `<last_run_ist>`" from meta.json. If `last_run_at` is null, show
   "Engine has not run yet — no live data." and an empty feed.
2. **Stale data:** if `last_run_at` is more than 36 hours old, show a
   visible stale-data banner ("Data may be stale — last successful
   check was …"). Still show the real history underneath.
3. **Fetch failure:** if either JSON fails to load, show an error
   state with a retry button. **Never** substitute demo/sample
   changes, and remove all demo data + "Demo / sample data" labels
   once wired to this contract.
4. **Per-bank coverage:** in the Companies view, show each bank's
   `pdp_count` / `pdp_checked` (product pages discovered vs checked),
   priority pages checked/failed, and `missing_slots`. A bank with
   `pdp_count: 0` has no PDP discovery (blocked sitemap/robots) — it
   must look degraded/blocked, not identical to a bank with no
   changes. `pdp_rotation_cycle_days > 1` means overflow PDPs are
   checked on rotation, not daily; say so if you show coverage depth.
5. **Alerts:** surface `alerts` somewhere visible (e.g. a coverage /
   engine-health section). A blocked bank is information, not noise.
   Fetch-failure alerts are capped per bank per run (default 5); the
   remainder collapse into one `fetch_failure` entry with
   `suppressed_count` and an empty `url` — render it as a summary
   line, not a page link.
6. **Baseline runs:** on the first run `baseline_run` is true and
   zero changes is expected. If the whole history is empty but
   `last_run_at` is set, say "Baseline established — changes will
   appear from tomorrow's check."
7. **Timestamps:** display `detected_at` converted to IST
   (Asia/Kolkata); keep the 1d/7d/1m filter on the raw UTC value.
8. **Reviewed/owner/playbook state** stays in localStorage as today —
   it is per-browser and does not sync across the team. Don't imply
   otherwise in the UI.

## Schema changes

`schema_version` is bumped on any breaking change. The frontend
should ignore unknown fields and tolerate missing optional ones
(`title_*`, `da_relevant`, `http_status`).
