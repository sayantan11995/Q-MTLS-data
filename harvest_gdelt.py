#!/usr/bin/env python3
"""
harvest_gdelt.py — collect article URLs from GDELT 2.0 DOC API.

Usage:
    python harvest_gdelt.py --subtopic c9_d_maui_fires
    python harvest_gdelt.py --subtopic c9_a_turkey_syria_eq --limit 200 --dry-run

Reads:
    c9_disasters_2023/subtopics/<subtopic>/keywords.json
    aggregator_blocklist.json

Writes (overwrites):
    c9_disasters_2023/subtopics/<subtopic>/article_urls.jsonl

Schema produced (one JSON object per line):
    {
      "id": "c9_<letter>_NNNNN",
      "url": str,
      "title": str (<=280 chars),
      "outlet": str,
      "pub_date": "YYYY-MM-DD" or null,
      "first_paragraph_preview": str (<=200 chars, your own neutral wording)
    }

Dependencies:
    pip install gdeltdoc requests tldextract
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Configuration — edit these if your folder layout differs
# ---------------------------------------------------------------------------

BENCHMARK_ROOT = Path(__file__).resolve().parent
CLUSTER_DIR = BENCHMARK_ROOT / "c9_disasters_2023"
BLOCKLIST_FILE = BENCHMARK_ROOT / "aggregator_blocklist.json"

# Per sub-topic GDELT search windows. Edit only if you have a reason.
WINDOWS = {
    "c9_a_turkey_syria_eq": ("2023-02-01", "2023-04-30"),
    "c9_b_morocco_eq":      ("2023-09-01", "2023-12-15"),
    "c9_c_libya_floods":    ("2023-09-01", "2023-11-30"),
    "c9_d_maui_fires":      ("2023-08-01", "2023-10-31"),
}

# Subtopic letter for the id (c9_a_00001 ...).
LETTER = {
    "c9_a_turkey_syria_eq": "a",
    "c9_b_morocco_eq":      "b",
    "c9_c_libya_floods":    "c",
    "c9_d_maui_fires":      "d",
}

# Cap GDELT pulls to prevent runaway requests. Bump if you must.
MAX_RECORDS_PER_QUERY = 250
MAX_TOTAL_RECORDS = 1000


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def load_blocklist() -> set[str]:
    """Load list of blocked host substrings from aggregator_blocklist.json."""
    if not BLOCKLIST_FILE.exists():
        return set()
    data = json.loads(BLOCKLIST_FILE.read_text(encoding="utf-8"))
    # File format expected: {"blocked_domains": ["topix.com", ...]} OR a flat list.
    if isinstance(data, dict):
        return set(data.get("blocked_domains", []))
    return set(data)


def host_of(url: str) -> str:
    return (urlparse(url).netloc or "").lower().lstrip("www.")


def is_blocked(url: str, blocklist: set[str]) -> bool:
    host = host_of(url)
    return any(b in host for b in blocklist)


def short_preview(text: str, limit: int = 200) -> str:
    """Trim and clean a string for first_paragraph_preview.

    Intentionally lossy: drops trailing whitespace, collapses inner
    whitespace, hard-cuts at limit. The student should NEVER bypass this.
    """
    if not text:
        return ""
    t = re.sub(r"\s+", " ", text).strip()
    if len(t) <= limit:
        return t
    return t[: limit - 3].rstrip() + "..."


def title_clean(title: str) -> str:
    return re.sub(r"\s+", " ", title or "").strip()[:280]


def outlet_from_domain(domain: str) -> str:
    """Map a GDELT 'domain' field to a human outlet name. Best-effort."""
    if not domain:
        return "unknown"
    domain = domain.lower().lstrip("www.")
    table = {
        "cnn.com": "CNN",
        "edition.cnn.com": "CNN",
        "aljazeera.com": "Al Jazeera",
        "bbc.com": "BBC",
        "bbc.co.uk": "BBC",
        "reuters.com": "Reuters",
        "apnews.com": "Associated Press",
        "nytimes.com": "The New York Times",
        "washingtonpost.com": "The Washington Post",
        "theguardian.com": "The Guardian",
        "npr.org": "NPR",
        "france24.com": "France 24",
        "dw.com": "Deutsche Welle",
        "cbsnews.com": "CBS News",
        "nbcnews.com": "NBC News",
        "abcnews.go.com": "ABC News",
        "pbs.org": "PBS NewsHour",
        "hawaiipublicradio.org": "Hawaii Public Radio",
        "civilbeat.org": "Honolulu Civil Beat",
        "staradvertiser.com": "Honolulu Star-Advertiser",
        "dailysabah.com": "Daily Sabah",
        "hurriyetdailynews.com": "Hurriyet Daily News",
        "moroccoworldnews.com": "Morocco World News",
    }
    if domain in table:
        return table[domain]
    # Fallback: title-case first label.
    label = domain.split(".")[0]
    return label.replace("-", " ").title()


def parse_seendate(s: str) -> str | None:
    """GDELT 'seendate' is YYYYMMDDhhmmss UTC. Return YYYY-MM-DD."""
    if not s or len(s) < 8:
        return None
    try:
        return datetime.strptime(s[:8], "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# GDELT query builder
# ---------------------------------------------------------------------------

def build_queries(keywords: dict) -> list[str]:
    """Build a small set of GDELT query strings from keywords.json.

    GDELT query syntax: tokens separated by spaces are AND'd; OR is explicit.
    See https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/
    """
    canon = keywords.get("canonical_keywords", [])
    entities = keywords.get("entity_keywords", [])
    events = keywords.get("event_keywords", [])

    queries = []
    # 1. Canonical phrase (high precision)
    if canon:
        queries.append(" OR ".join(f'"{k}"' for k in canon[:3]))
    # 2. Entity + event combos (medium precision, broader recall)
    for ent in entities[:3]:
        for evt in events[:3]:
            queries.append(f'"{ent}" "{evt}"')
    # Deduplicate while preserving order.
    seen, out = set(), []
    for q in queries:
        if q and q not in seen:
            seen.add(q)
            out.append(q)
    return out


def call_gdelt(query: str, start: str, end: str, max_records: int) -> list[dict]:
    """Run one GDELT DOC API query. Returns raw article dicts."""
    try:
        from gdeltdoc import GdeltDoc, Filters
    except ImportError:
        sys.exit("pip install gdeltdoc")

    gd = GdeltDoc()
    f = Filters(
        keyword=query,
        start_date=start,
        end_date=end,
        num_records=min(max_records, MAX_RECORDS_PER_QUERY),
        country=None,
        language="english",
    )
    try:
        df = gd.article_search(f)
    except Exception as e:
        print(f"  [warn] GDELT error on {query!r}: {e}", file=sys.stderr)
        return []
    if df is None or len(df) == 0:
        return []
    return df.to_dict("records")


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def harvest(subtopic: str, limit: int, dry_run: bool) -> None:
    if subtopic not in WINDOWS:
        sys.exit(f"unknown sub-topic {subtopic}; pick from {list(WINDOWS)}")

    sdir = CLUSTER_DIR / "subtopics" / subtopic
    if not sdir.exists():
        sys.exit(f"sub-topic dir not found: {sdir}")

    keywords = json.loads((sdir / "keywords.json").read_text(encoding="utf-8"))
    queries = build_queries(keywords)
    if not queries:
        sys.exit(f"no queries built from {sdir/'keywords.json'}; check that file")

    start, end = WINDOWS[subtopic]
    blocklist = load_blocklist()
    seen_urls: set[str] = set()
    rows: list[dict] = []
    counter = 1

    print(f"[{subtopic}] window {start} → {end}, {len(queries)} queries")
    for q in queries:
        if len(rows) >= MAX_TOTAL_RECORDS or len(rows) >= limit:
            break
        print(f"  query: {q}")
        records = call_gdelt(q, start, end, max_records=MAX_RECORDS_PER_QUERY)
        added = 0
        for r in records:
            url = (r.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            if is_blocked(url, blocklist):
                continue
            domain = (r.get("domain") or host_of(url)).lower().lstrip("www.")
            row = {
                "id": f"c9_{LETTER[subtopic]}_{counter:05d}",
                "url": url,
                "title": title_clean(r.get("title") or ""),
                "outlet": outlet_from_domain(domain),
                "pub_date": parse_seendate(r.get("seendate") or r.get("seen_date") or ""),
                "first_paragraph_preview": short_preview(
                    # GDELT does not give a paragraph; we synthesise a neutral
                    # ≤200-char preview from the title plus a generic frame.
                    # If you want a richer preview, paraphrase the title in your
                    # OWN words manually for the top 50; do NOT scrape article HTML.
                    f"{r.get('title') or ''}".strip()
                ),
            }
            seen_urls.add(url)
            rows.append(row)
            counter += 1
            added += 1
            if len(rows) >= limit:
                break
        print(f"    +{added} (running total {len(rows)})")
        time.sleep(1.0)  # Be polite to the GDELT host.

    print(f"[{subtopic}] collected {len(rows)} URLs")
    # Outlet distribution sanity check.
    from collections import Counter
    outlet_counts = Counter(r["outlet"] for r in rows)
    top_outlet, top_count = outlet_counts.most_common(1)[0] if rows else ("-", 0)
    share = top_count / len(rows) if rows else 0.0
    print(f"  top outlet: {top_outlet} ({top_count} = {share:.0%})")
    print(f"  10 most-frequent outlets:")
    for outlet, n in outlet_counts.most_common(10):
        print(f"    {n:4d}  {outlet}")

    if share > 0.40:
        print(
            f"  WARN: top outlet = {share:.0%} > 40%. Broaden query "
            f"(try synonyms from keywords.json/entity_keywords) and rerun."
        )

    if dry_run:
        print("(dry-run: not writing file)")
        return

    out_path = sdir / "article_urls.jsonl"
    with out_path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"  wrote {out_path}")


# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="Harvest GDELT URLs for one C9 sub-topic")
    ap.add_argument("--subtopic", required=True, choices=list(WINDOWS),
                    help="Sub-topic id to harvest")
    ap.add_argument("--limit", type=int, default=600,
                    help="Stop after collecting this many URLs (default: 600)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Print results but do not write article_urls.jsonl")
    args = ap.parse_args()
    harvest(args.subtopic, args.limit, args.dry_run)


if __name__ == "__main__":
    main()
