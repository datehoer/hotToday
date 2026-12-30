"""Describe what survived storage separately from HTTP and queue state."""

from collections import Counter
from datetime import UTC, date, datetime

from .article_cleanup import EDITORIAL_LEADS
from .articles import publication

# Editorial review thresholds in calendar days. Monthly series have observation
# periods, not publication dates, and must not be dated using the collection time.
REVIEW_DAYS = {
    "ars_ai": 7, "indianexpress": 7, "dawn": 7, "science_news": 14,
    "nature_news": 14, "nature_research": 30, "meti": 14, "mas": 30, "bls": 62,
}


def describe(run, rows, board, errors):
    """Only accepted run items count. An old version behind a new lead is not a new body."""
    source = run["source"]
    kinds = Counter(r.get("article_kind", "article") for r in rows)
    summaries = sum(bool((r.get("summary") or "").strip()) for r in rows if r.get("article_kind") == "lead")
    editorial = sum(r.get("lead_reason") in EDITORIAL_LEADS for r in rows)
    restricted = sum(r.get("lead_reason") == "restricted" for r in rows)
    content = next((k for k in ("article", "dataset", "abstract") if kinds[k]), None)
    if not content:
        content = "summary" if summaries else "lead" if rows else "board" if board else "empty"
    index_errors = [e for e in errors if e.get("stage") in ("index", "index_parse", "board", "release")]
    if run["url"] or source == "bls_data":
        index = "not_requested"
    elif rows or board:
        index = "partial" if index_errors else "ok"
    else:
        index = "failed" if index_errors else "unknown"

    issues = [e for e in errors if e.get("reason") != "restricted"]
    detail_errors = [e for e in issues if e.get("stage") in (
        "detail", "detail_parse", "parse", "attachment", "attachment_parse", "dataset", "store")]
    rss_only = source == "ars_ai" and rows and all(r.get("lead_reason") == "rss_only" for r in rows)
    metadata_only = rows and all(r.get("lead_reason") == "metadata_only" for r in rows)
    if (not run["details"] or rss_only or metadata_only or source == "cna"
            or (index == "failed" and not detail_errors)):
        detail = "not_requested"
    elif content in ("article", "dataset", "abstract"):
        detail = "partial" if detail_errors or kinds["lead"] > restricted + editorial else "ok"
    elif detail_errors:
        detail = "failed"
    elif restricted:
        detail = "restricted"
    else:
        detail = "unknown"
    days = []
    for row in rows:
        stamp, day = publication(dict(row, source=source))
        if stamp or day:
            days.append(stamp.date() if stamp else day)
    latest = max(days, default=None)
    return {
        "index": index, "detail": detail, "content": content,
        "editorial_leads": editorial, "summaries": summaries, "restricted": restricted, "issues": len(issues),
        "latest_publication": latest.isoformat() if latest else None,
        "review_days": REVIEW_DAYS.get(source),
    }


def stale(info):
    if not info.get("latest_publication") or not info.get("review_days"):
        return False
    return (datetime.now(UTC).date() - date.fromisoformat(info["latest_publication"])).days > info["review_days"]
