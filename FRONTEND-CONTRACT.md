# RivalLens frontend contract

How the Google AI Studio app consumes this engine's data. The app must
fetch **real data only** — when data is missing or stale, show that
honestly. Never fall back to demo/mock changes.

## URLs to fetch

Replace `<OWNER>` and `<REPO>` with the GitHub owner and repo name
(e.g. `imharshkumargupta` / `rivallens-engine`):

```
https://raw.githubusercontent.com/<OWNER>/<REPO>/main/data/changes.json
https://raw.githubusercontent.com/<OWNER>/<REPO>/main/data/meta.json
```

Notes:

- The repo must be **public** for these URLs to work without a token.
  Never embed a GitHub token in the frontend.
- raw.githubusercontent.com caches for ~5 minutes. Append a cache
  buster if needed: `?t=<current epoch minutes>`.
- Fetch both files on app load. `meta.json` is small; use it for the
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
| `page_type` | string | `Homepage`, `Savings Account`, `Credit Cards`, `Personal Loan`, `FD Rates`, `Offers`, `Rates`, `Blog / Content`, `Other`, … |
| `url` | string | The page that changed. Link out to it. |
| `detected_at` | string | ISO 8601 UTC. **All time filtering uses this.** |
| `source_layer` | string | `priority` (deep diff), `sitemap-new`, `sitemap-removed`, `sitemap-lastmod`, `sitemap-deep`, `rotation`. |
| `category` | string | `Rate change`, `Offer change`, `Fee / eligibility change`, `CTA / journey change`, `Headline / positioning change`, `Content change`, `New page`, `Page removed`, `Page updated (lastmod)`, `Redirect changed`, `Rates document updated`. |
| `importance` | string | `High` / `Medium` / `Low`. Default feed: hide Low. |
| `summary` | string | One-line rule-based summary. Show as-is. |
| `before` | string[] | Removed text lines (max 6), or `[old_url]`/`[old_lastmod]`. May be empty. |
| `after` | string[] | Added text lines (max 6), or `[new_url]`/`[new_lastmod]`. May be empty. |
| `title_before` / `title_after` | string | Only on deep-diff records. |
| `da_relevant` | bool | Only on sitemap records. |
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
      "detected_at": "2026-12-19T01:31:04Z"
    }
  ]
}
```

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
   `sitemap_entry_count`, priority pages checked/failed, and
   `missing_slots`. A bank with failures or alerts must look
   degraded/blocked — not identical to a bank with no changes.
5. **Alerts:** surface `alerts` somewhere visible (e.g. a coverage /
   engine-health section). A blocked bank is information, not noise.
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
