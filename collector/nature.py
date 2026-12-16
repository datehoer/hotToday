"""Verified open publisher PDFs for Nature Research. Never follow metadata URLs."""

import asyncio
import json
import re
import sys
import time
import unicodedata
from collections import Counter
from datetime import date
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode

from curl_cffi import requests
from yarl import URL

from . import db, network, transport
from .article_cleanup import feed_summary

SOURCE = "nature_research"
ARTICLE = re.compile(r"https://www\.nature\.com/articles/(s41586-[0-9]{3}-[0-9]{5}-[a-z0-9])/?")
LICENSES = {"cc-by": "https://creativecommons.org/licenses/by/4.0",
            "cc-by-nc-nd": "https://creativecommons.org/licenses/by-nc-nd/4.0"}
FIELDS = ("hot_url", "hot_label", "doi", "article_date", "article_published_at", "article_credit",
          "summary", "metadata_source", "feed_channel", "source_record", "original_url", "source")


def normalize(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def identifier(row):
    match = ARTICLE.fullmatch(row["hot_url"])
    if match:
        doi = "10.1038/" + match[1]
        if row.get("doi", doi) == doi:
            return doi


async def metadata(url):
    page = await transport.fetch(url, allowed=lambda u: u == url, stage="metadata",
                                 retries=0, timeout=15, max_bytes=4 << 20)
    return json.loads(page.text)


async def by_url(url):
    """A first-time single URL may not be in the current feed or the database."""
    doi = identifier({"hot_url": url})
    if not doi:
        raise ValueError
    record = (await metadata("https://api.crossref.org/works/" + doi))["message"]
    title = feed_summary(record["title"][0])
    if (record["DOI"] != doi or record.get("type") != "journal-article" or record.get("update-to")
            or not title or re.match(r"(?i)^(?:(?:author|publisher) )?correction\b|^retraction\b|^addendum\b", title)):
        raise ValueError
    authors = [f"{a.get('given', '')} {a.get('family', '')}".strip() for a in record.get("author", [])]
    row = dict(source=SOURCE, hot_url=url, original_url=url, doi=doi, hot_label=title,
               article_credit=", ".join(authors)[:500], feed_channel=SOURCE, metadata_source="Crossref")
    parts = record.get("published", {}).get("date-parts", [[]])[0]
    if len(parts) == 3:
        row["article_date"] = date(*parts).isoformat()
    if record.get("abstract"):
        row["summary"] = feed_summary(record["abstract"])
    return row, record


async def locations(dois):
    query = urlencode({"filter": "doi:" + "|".join("https://doi.org/" + doi for doi in dois),
                       "select": "doi,ids,is_retracted,open_access,locations", "per_page": len(dois)})
    data = await metadata(str(URL("https://api.openalex.org/works?" + query)))
    return {work["doi"]: work for work in data["results"]}


def permission(work, record, row):
    """Require agreement on the version of record, license and exact publisher file."""
    doi, pdf = row["doi"], row["hot_url"].rstrip("/") + ".pdf"
    if (record["DOI"] != doi or work["doi"] != "https://doi.org/" + doi
            or normalize(record["title"][0]) != normalize(row["hot_label"])
            or record.get("update-to") or work.get("is_retracted") is not False
            or not work["open_access"]["is_oa"]):
        return None
    if not any(link.get("URL") == pdf and link.get("content-version") == "vor"
               and link.get("content-type") == "application/pdf" for link in record.get("link", [])):
        return None
    licenses = {entry["URL"].rstrip("/") for entry in record.get("license", [])
                if entry.get("content-version") == "vor"
                and entry["start"]["timestamp"] <= time.time() * 1000}
    for location in work["locations"]:
        key = location.get("license")
        if (location.get("is_oa") is True and location.get("version") == "publishedVersion"
                and location.get("pdf_url") == pdf and key in LICENSES and licenses == {LICENSES[key]}):
            return key


async def extract(raw, row, *, verify=None):
    if not raw.startswith(b"%PDF-") or not raw.rstrip().endswith(b"%%EOF"):
        raise ValueError
    for engine in ("pypdf", "pypdfium2"):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", str(Path(__file__).with_name("nature_pdf.py")), engine,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env={"LANG": "C.UTF-8"})
        try:
            async with asyncio.timeout(32):
                output, _ = await proc.communicate(raw)
        except TimeoutError:
            continue
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            continue
        pages = json.loads(output)
        text = "\n\n".join(pages)
        if len(pages) < 2 or len(text) < 5000 or not all(p.strip() for p in pages):
            continue
        valid = verify(pages[0], text) if verify else (
            re.search(re.escape(row["doi"]) + r"(?![\w-])", pages[0])
            and normalize(row["hot_label"]) in normalize(pages[0])
            and row["license_url"].removeprefix("https://") in "".join(text.split()))
        if valid:
            return dict(content=text, pdf_parser=engine, pdf_pages=len(pages),
                        pdf_sha256=sha256(raw).hexdigest())
    raise ValueError


async def download(row):
    url = row["pdf_url"]
    # Fresh anonymous cookies per paper. Only the existing Nature guest route is allowed.
    with network.board_policy(network.Policy(client="curl_cffi", route="direct", retries=0)):
        page = await transport.fetch(url, allowed=lambda u: u == url, stage="nature_pdf",
                                     types={"application/pdf"}, guest_jar=requests.Cookies(),
                                     retries=0, max_bytes=64 << 20, timeout=50)
    return await extract(page.body, row)


def history(urls):
    with db.transaction() as cur:
        cur.execute("""SELECT a.url,v.payload FROM content.article a
            JOIN LATERAL (SELECT payload FROM content.article_version
              WHERE article_id=a.id ORDER BY id DESC LIMIT 1) v ON true
            WHERE a.source=%s AND a.url=ANY(%s)""", (SOURCE, urls))
        return {r["url"]: r["payload"] for r in cur.fetchall()}


def cached(row):
    with db.transaction() as cur:
        cur.execute("""SELECT content,pdf_parser,pdf_pages,pdf_sha256 FROM content.nature_pdf
            WHERE doi=%s AND license_url=%s AND title=%s AND pdf_url=%s
              AND fetched_at > now()-interval '30 days'""",
                    (row["doi"], row["license_url"], row["hot_label"], row["pdf_url"]))
        return cur.fetchone()


def save(cur, row, pdf):
    # The noncommercial body exists only here. It never enters an article, observation or job stats.
    cur.execute("""INSERT INTO content.nature_pdf
        (doi,title,license_url,pdf_url,content,pdf_parser,pdf_pages,pdf_sha256)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (doi) DO UPDATE SET title=excluded.title,license_url=excluded.license_url,
          pdf_url=excluded.pdf_url,content=excluded.content,pdf_parser=excluded.pdf_parser,
          pdf_pages=excluded.pdf_pages,pdf_sha256=excluded.pdf_sha256,fetched_at=clock_timestamp()""",
                (row["doi"], row["hot_label"], row["license_url"], row["pdf_url"],
                 pdf["content"], pdf["pdf_parser"], pdf["pdf_pages"], pdf["pdf_sha256"]))


def lead(row, previous):
    clean = {key: row[key] for key in FIELDS if key in row}
    for key in ("summary", "metadata_source", "article_credit", "hot_label"):
        if not clean.get(key) and previous.get(key):
            clean[key] = previous[key]
    clean.update(article_kind="lead", content="", lead_reason="metadata_only", original_publisher="Nature",
                 fulltext_status="pending", tables=[], attachments=[])
    return clean


async def enrich(rows, stats, pending, record=None, *, works=None):
    targets = {}
    for row in rows:
        if doi := identifier(row):
            row["doi"] = doi
            targets[doi] = row
        else:
            row["fulltext_status"] = "invalid_identifier"
    if not targets:
        return
    if works is None:
        works = await locations(targets)
    for doi, row in targets.items():
        work = works.get("https://doi.org/" + doi)
        if not work:
            row["fulltext_status"] = "metadata_unavailable"
            continue
        if work.get("is_retracted") is True:
            row.update(fulltext_status="retracted", lead_reason="restricted")
            continue
        if work.get("open_access", {}).get("is_oa") is False:
            row.update(fulltext_status="no_open_license", lead_reason="restricted")
            continue
        try:
            evidence = record or (await metadata("https://api.crossref.org/works/" + doi))["message"]
            key = permission(work, evidence, row)
            if not key:
                row["fulltext_status"] = "license_unconfirmed"
                continue
            row.update(license=key, license_url=LICENSES[key], pdf_url=row["hot_url"].rstrip("/") + ".pdf")
            pdf = await asyncio.to_thread(cached, row)
            if pdf:
                stats["pdf_cached"] = stats.get("pdf_cached", 0) + 1
            else:
                pdf = await download(row)
                pending[doi] = pdf
            row.update({k: pdf[k] for k in ("pdf_parser", "pdf_pages", "pdf_sha256")})
            if key == "cc-by":
                row.update(article_kind="article", content=pdf["content"], fulltext_status="complete")
                row.pop("lead_reason", None)
            else:
                row.update(fulltext_status="noncommercial_only", lead_reason="restricted")
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, transport.FetchError) as exc:
            row["fulltext_status"] = "pdf_failed" if "license" in row else "metadata_unavailable"
            stats["errors"].append({"stage": "nature_pdf" if "license" in row else "metadata",
                                    "reason": getattr(exc, "reason", type(exc).__name__), "url": row["hot_url"]})


async def collect(site, run, deadline):
    url = run["url"]
    record = None
    if url:
        previous = await asyncio.to_thread(history, [url])
        row = previous.get(url)
        if not row:
            row, record = await by_url(url)
        rows, stats = [row], {"attempted": 1, "errors": []}
    else:
        rows, stats = await site.collect(SOURCE, limit=run["item_limit"], include_details=True,
                                         research_pdf=True)
        previous = await asyncio.to_thread(history, [r["hot_url"] for r in rows]) if rows else {}
    rows = [lead(r, previous.get(r["hot_url"], {})) for r in rows]
    pending = run["nature_pdfs"] = {}
    try:
        async with asyncio.timeout_at(deadline - 3):
            from . import nature_public

            dois = [doi for r in rows if (doi := identifier(r))]
            try:
                works = await locations(dois) if dois else {}
            except (transport.FetchError, ValueError, KeyError, TypeError):
                works = {}
                stats["errors"].append({"stage": "metadata", "reason": "openalex_unavailable"})
            await enrich(rows, stats, pending, record, works=works)
            for row in rows:
                if identifier(row):
                    work = works.get("https://doi.org/" + row["doi"], {})
                    await nature_public.supplement(row, work, previous.get(row["hot_url"], {}), run, stats)
    except Exception as exc:  # Keep the feed and already verified articles if an API or parser fails.
        stats["errors"].append({"stage": "nature_pdf", "reason": getattr(exc, "reason", type(exc).__name__)})
    for row in rows:
        if row["fulltext_status"] == "pending":
            row["fulltext_status"] = "deferred"
    stats["fulltext"] = dict(Counter(row["fulltext_status"] for row in rows))
    stats["pdf_downloaded"] = len(pending)
    stats["article"] = sum(row["article_kind"] == "article" for row in rows)
    stats["lead"] = len(rows) - stats["article"]
    return rows, stats
