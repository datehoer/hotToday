"""When Nature is unavailable, preserve clearly attributed bibliographic leads only."""

import asyncio
import json
import re
from datetime import date
from urllib.parse import urlencode

from yarl import URL

from collector import network, transport
from collector.article_cleanup import feed_summary

from .sources import accepts

TYPES = {"nature_news": "News", "nature_research": "Journal Article"}
API = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"


def endpoint(source):
    # Narrow news at the server. The journal's research, corrections and notices
    # share an identifier family, so check their publication types locally.
    search = "ISSN:0028-0836 AND SRC:MED"
    if source == "nature_news":
        search += " AND PUB_TYPE:News"
    query = urlencode(dict(query=search, resultType="core", format="json",
                           pageSize=25 if source == "nature_news" else 40,
                           sort="FIRST_PDATE_D desc"))
    return str(URL(API + "?" + query))


def _text(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def _lead(source, record):
    if not isinstance(record, dict) or record.get("source") != "MED":
        return None
    info = record.get("journalInfo")
    journal = info.get("journal") if isinstance(info, dict) else None
    if not isinstance(journal, dict) or journal.get("issn") != "0028-0836":
        return None
    types = record.get("pubTypeList")
    genres = types.get("pubType") if isinstance(types, dict) else None
    if not isinstance(genres, list) or TYPES[source] not in genres:
        return None
    if any(re.search("erratum|retract|correction|withdrawn", _text(g), re.I) for g in genres):
        return None
    doi = _text(record.get("doi")).lower()
    url = "https://www.nature.com/articles/" + doi.removeprefix("10.1038/")
    if not doi.startswith("10.1038/") or not accepts(source, url):
        return None
    title = feed_summary(_text(record.get("title")))[:600]
    if not title or re.match(r"(?i)^(?:(?:author|publisher) )?correction\b|^retraction\b|^addendum\b", title):
        return None
    try:
        day = date.fromisoformat(_text(record.get("firstPublicationDate")))
    except ValueError:
        return None
    row = dict(hot_url=url, hot_label=title, doi=doi, article_date=day.isoformat(),
               article_credit=_text(record.get("authorString"))[:500], feed_channel=source,
               original_publisher="Nature",
               metadata_source="Europe PMC", article_kind="lead", lead_reason="metadata_only")
    if source == "nature_research" and (summary := feed_summary(_text(record.get("abstractText")))):
        row["summary"] = summary
    return row


async def supplement(run):
    """One fixed, public metadata query. Never follow a link returned by the API."""
    activity = network.current()
    if activity and activity.probe:
        return
    # On a successful feed retain its order and membership. Only enrich missing
    # research summaries after detail failures, matching the exact Nature identifier.
    missing = {row["hot_url"]: row for row in run.rows if row["article_kind"] == "lead"
               and not row.get("summary") and run.source == "nature_research"}
    if run.rows and not missing:
        return
    if not any(e["reason"] in {"challenge", "http_403", "access_denied", "identity_redirect",
                               "login_required", "restricted", "unavailable", "timeout", "network"}
               for e in run.errors):
        return
    # Reserve the worker's final seconds for returning existing feed rows.
    remaining = run.reader.deadline - asyncio.get_running_loop().time()
    if remaining < 1:
        run.stats["metadata_skipped_deadline"] += 1
        return
    endpoint_url = endpoint(run.source)
    try:
        async with asyncio.timeout(min(45, remaining)):
            page = await transport.fetch(endpoint_url, allowed=lambda u: u == endpoint_url,
                                         stage="metadata", retries=0, timeout=42,
                                         types={"application/json"}, max_bytes=4194304)
        data = json.loads(page.text)
        records = data["resultList"]["result"]
        if not isinstance(records, list):
            raise ValueError
    except transport.FetchError as exc:
        run.error("metadata", exc.reason, API, exc.status)
        return
    except TimeoutError:
        run.error("metadata", "timeout", API)
        return
    except (TypeError, KeyError, ValueError, RecursionError):
        run.error("metadata", "invalid_metadata", API)
        return
    found = {}
    for entry in records:
        if row := _lead(run.source, entry):
            found.setdefault(row["hot_url"], row)
    if not found:
        run.error("metadata", "no_matching_metadata", API)
        return
    if run.rows:
        for url, row in missing.items():
            extra = found.get(url)
            if extra and extra.get("summary") and row.get("doi", extra["doi"]) == extra["doi"]:
                row.update(summary=extra["summary"], metadata_source="Europe PMC")
                run.stats["metadata_summaries"] += 1
    else:
        for row in list(found.values())[:run.limit]:
            run.add(row)
            run.stats["metadata_leads"] += 1
