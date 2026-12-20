#!/usr/bin/env python3
"""One-off, auditable cleanup of feed noise already in data/.

Why this exists (20 Dec 2026): the 18-19 Dec runs put 335 noise
records in the feed the team sees —
  * 105 Federal Bank "Redirect changed" records that were really
    its Radware bot wall (validate.perfdrive.com) answering with a
    fresh tokenised URL on every fetch; the page was never read.
  * 148 ICICI "New page" records from a sitemap expansion listing
    pre-existing pages (lastmods mostly 2021-2025), not launches.
  * 82 "Page updated (lastmod)" records — a moved sitemap timestamp
    is not a content change.
checker.py now prevents all three and self-cleans history on every
run (clean_history_records). This script applies the exact same
rules immediately, without waiting for the next run, and recomputes
the derived counts in meta.json / pdps.json so nothing disagrees.

Usage:
  python3 clean_history.py            # dry run: report only
  python3 clean_history.py --apply    # rewrite data/*.json
"""
import argparse
import json
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import checker  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--apply", action="store_true",
                    help="rewrite the data files (default: dry run)")
    args = ap.parse_args(argv)
    data = Path(args.data_dir)

    changes = json.loads((data / "changes.json").read_text())
    records = changes.get("changes", [])
    kept, removed = checker.clean_history_records(records)

    def by_bank(rows):
        return dict(sorted(Counter(r["company"] for r in rows).items()))

    print(f"changes.json: {len(records)} -> {len(kept)} "
          f"({removed} noise records removed)")
    print(f"  before by bank: {by_bank(records)}")
    print(f"  after  by bank: {by_bank(kept)}")
    removed_by_class = Counter(r["category"] for r in records) - \
        Counter(r["category"] for r in kept)
    print(f"  removed by class: {dict(removed_by_class)}")
    if not args.apply:
        print("Dry run only. Re-run with --apply to rewrite data/.")
        return 0

    changes["changes"] = kept
    changes["change_count"] = len(kept)
    (data / "changes.json").write_text(json.dumps(changes, indent=1))

    meta_path = data / "meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
        meta["total_changes_in_history"] = len(kept)
        meta["history_noise_records_cleaned"] = removed
        meta_path.write_text(json.dumps(meta, indent=1))

    pdps_path = data / "pdps.json"
    if pdps_path.exists():
        catalogue = json.loads(pdps_path.read_text())
        generated = checker._parse_ts(catalogue.get("generated_at"))
        cutoff = generated - timedelta(days=30)
        stats = {}
        for rec in kept:
            key = (rec.get("company_id"), rec.get("url"))
            when = checker._parse_ts(rec.get("detected_at"))
            entry = stats.setdefault(
                key, {"last_change_at": None, "change_count_30d": 0})
            if entry["last_change_at"] is None or \
                    when > checker._parse_ts(entry["last_change_at"]):
                entry["last_change_at"] = rec["detected_at"]
            if when >= cutoff:
                entry["change_count_30d"] += 1
        for cid, bank in catalogue.get("companies", {}).items():
            for page in bank.get("pdps", []):
                entry = stats.get((cid, page["url"]), {})
                page["last_change_at"] = entry.get("last_change_at")
                page["change_count_30d"] = entry.get("change_count_30d", 0)
        pdps_path.write_text(json.dumps(catalogue, indent=1))

    print("Applied. Commit data/ with a message naming this cleanup.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
