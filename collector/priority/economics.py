"""TSMC monthly releases, BLS news releases and a narrow SEC EDGAR watchlist."""

import asyncio
import calendar
import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from collector import network
from collector.article_cleanup import strip_ads

from .articles import feed_items
from .common import clean, html, links, paragraphs, published, table_text, tables_of

TSMC = "https://pr.tsmc.com/english/latest-news"
IR = "https://investor.tsmc.com/english/monthly-revenue"
REVENUE_TITLE = re.compile(r"TSMC ([A-Za-z]+) (20\d\d) Revenue Report", re.IGNORECASE)
MONTHS = {m[:3].lower(): i for i, m in enumerate(calendar.month_name) if i}
BLS_DIRECTORY = "https://www.bls.gov/bls/newsrels.htm"
BLS_FEEDS = {key: f"https://www.bls.gov/feed/{key}.rss" for key in ("cpi", "empsit")}
BLS_TITLES = {"cpi": "Consumer Price Index", "empsit": "The Employment Situation"}
BLS_PDFS = {f"https://www.bls.gov/news.release/pdf/{key}.pdf": title for key, title in BLS_TITLES.items()}
CIKS = ("1045810", "320193", "789019")  # NVIDIA, Apple, Microsoft
SEC_ROUTE = (r"www\.sec\.gov/Archives/edgar/data/(?:" + "|".join(CIKS)
             + r")/\d{18}/[A-Za-z0-9_-]+\.html?")


def _annual(text, year):
    doc = html(text)
    monthly = {}
    for table in doc.select("table"):
        label = clean(table.find_previous("p"))
        if not re.search("Millions of New Taiwan Dollars", label, re.IGNORECASE):
            continue
        if not all(word in clean(table) for word in ("Month", "Net Revenue", "YoY")):
            continue
        for tr in table.select("tr"):
            cells = [clean(td) for td in tr.find_all("td")]
            if len(cells) != 3 or not re.fullmatch(r"[0-9,]+", cells[1]):
                continue
            month = MONTHS.get(cells[0][:3].lower())
            if month:
                period = f"{year}-{month:02d}"
                monthly[period] = {"period": period, "unit": label, "currency": "TWD",
                                   "net_revenue_millions": cells[1], "yoy": cells[2]}
    return monthly


def _reported(text, period):
    data = {"period": period, "currency": "TWD"}
    amounts = re.findall(r"NT\$\s*([\d,.]+)\s+(billion|million)", text, re.IGNORECASE)
    for field, (value, unit) in zip(("revenue", "year_to_date"), amounts):
        data[field] = {"value": value, "unit": unit, "currency": "TWD"}
    changes = re.findall(r"(increase|decrease) of\s+([\d.]+)\s*percent\s+from\s+([A-Za-z]+) (20\d\d)",
                         text, re.IGNORECASE)
    for direction, percent, month, year in changes:
        if month[:3].lower() not in MONTHS:
            continue
        base = f"{year}-{MONTHS[month[:3].lower()]:02d}"
        y, m = map(int, period.split("-"))
        if base == f"{y - 1}-{m:02d}":
            key = "yoy"
        elif base == f"{y - int(m == 1)}-{m - 1 if m > 1 else 12:02d}":
            key = "mom"
        else:
            continue
        data[key] = ("-" if direction.lower() == "decrease" else "") + percent + "%"
    total = re.search(r"(increase|decrease) of ([\d.]+) percent compared to the same period", text, re.IGNORECASE)
    if total:
        data["year_to_date_yoy"] = ("-" if total[1].lower() == "decrease" else "") + total[2] + "%"
    return data


async def _annual_read(run, url):
    page = await run.fetch(url, "dataset", allowed=lambda s: s.rstrip("/") == url.rstrip("/"))
    run.stats["revenue_table_requests"] += 1
    if not page:
        run.stats["revenue_table_unavailable"] += 1
        return {}
    data = _annual(page.text, url.rstrip("/").split("/")[-1])
    if not data:
        run.error("dataset", "missing_revenue_table", url)
        run.stats["revenue_table_unavailable"] += 1
    else:
        run.stats["revenue_table_ok"] += 1
    return data


def _annual_line(row):
    return (f"{row['period']} | Consolidated Net Revenue {row['net_revenue_millions']} "
            f"{row['unit']} | YoY Change {row['yoy']}")


async def tsmc(run, url):
    if url and url.startswith(IR + "/"):
        run.stats["attempted"] += 1
        data = await _annual_read(run, url)
        if data:
            title = url.rstrip("/").split("/")[-1] + " TSMC Monthly Revenue"
            run.add(url, title, "\n".join(map(_annual_line, data.values())), kind="dataset",
                    credit="TSMC", tables=[{"caption": title, "rows": list(data.values())}])
        return
    if url:
        items = [{"url": url, "label": ""}]
    else:
        page = await run.fetch(TSMC, "index", allowed=lambda t: t.rstrip("/") == TSMC)
        if not page:
            return
        items = [a for a in links(html(page.text), TSMC)
                 if run.allowed(a["url"]) and REVENUE_TITLE.search(a["label"])]
        if not items:
            run.error("index", "empty_index", TSMC)
    years = {}
    for entry in items[:run.limit]:
        run.stats["attempted"] += 1
        target = entry["url"]
        if not run.details:
            run.add(target, entry["label"], kind="lead", credit="TSMC",
                    **published(entry["label"].split(" ")[0]))
            continue
        response = await run.fetch(target)
        run.stats["release_requests"] += 1
        if not response:
            run.stats["release_unavailable"] += 1
            if entry["label"]:
                run.add(target, entry["label"], kind="lead", credit="TSMC",
                        lead_reason=run.errors[-1]["reason"], **published(entry["label"].split(" ")[0]))
            continue
        doc = html(response.text)
        title = clean(doc.select_one("h1.node__title, h1"))
        match = REVENUE_TITLE.search(title)
        if not match or not (month := MONTHS.get(match[1][:3].lower())):
            run.stats["release_unavailable"] += 1
            run.error("parse", "not_monthly_revenue", target)
            continue
        year = match[2]
        period = f"{year}-{month:02d}"
        body = doc.select_one(".field--name-body")
        if body:
            for node in body.select("aside,footer,[hidden],.file-download,script,style"):
                node.decompose()
        prose = paragraphs(body) if body else ""
        report = _reported(prose, period)
        has_release = bool(re.search(r"\brevenue\b", prose, re.IGNORECASE) and report.get("revenue"))
        stamp = published(clean(doc.select_one(".entry-date time")))
        attachments = [{**r, "type": "pdf"} for r in links(doc, target, '.file-download a[href$=".pdf"]')]
        annual_url = f"{IR}/{year}"
        if year not in years:
            years[year] = await _annual_read(run, annual_url)
        tables = tables_of(body) if body else []
        parts = [table_text(tables)]
        run.stats["release_ok" if has_release else "release_unavailable"] += 1
        if has_release:
            # Keep the release in ordinary article exports, including its original units.
            parts.insert(0, prose)
            tables.insert(0, {"caption": title, "rows": [report]})
        annual = years[year].get(period)
        if annual:
            tables.append({"caption": "Consolidated Net Revenue", "url": annual_url, "rows": [annual]})
            parts.append(_annual_line(annual))
        content = "\n".join(filter(None, parts))
        run.add(target, title, content, kind="article" if has_release else "dataset",
                credit="TSMC", period=period, attachments=attachments, tables=tables, **stamp)


def _release_time(text):
    stamp = re.search(r"(\d{1,2}):(\d\d)\s*([ap])\.?m\.?\s*\(ET\).{0,40}?"
                      r"([A-Za-z]+ \d{1,2}, 20\d\d)", text, re.IGNORECASE)
    if stamp:
        try:
            date = datetime.strptime(f"{stamp[4]} {stamp[1]}:{stamp[2]} {stamp[3]}M", "%B %d, %Y %I:%M %p")
            return {"article_published_at": date.replace(tzinfo=ZoneInfo("America/New_York")).isoformat()}
        except ValueError:
            pass
    return {}


def _bls_report(run, response, item):
    doc = html(response.text)
    body = doc.select_one("#bodytext, #news-release, .news-release, main article")
    if not body:
        run.error("parse", "missing_text", response.url)
        run.add(response.url, kind="lead", **item)
        return
    strip_ads(body)
    for tag in body.select('script,style,nav,aside,footer,[hidden]'):
        tag.decompose()
    tables = tables_of(body)
    prose = paragraphs(body)
    release = clean(body)
    item.update(_release_time(release))
    content = "\n\n".join(filter(None, (prose, table_text(tables))))
    period = re.search(r"(?:Consumer Price Index(?: Summary)?|The Employment Situation)\s*[-–—:]\s*"
                       r"([A-Za-z]+)\s+(20\d\d)", release, re.IGNORECASE)
    if period and (month := MONTHS.get(period[1][:3].lower())):
        item["period"] = f"{period[2]}-{month:02d}"
    item["event_key"] = item.get("period") or item.get("article_published_at", "")
    item["title"] = clean(body.select_one("h1")) or item.get("title") or clean(doc.title)
    catalog_files = item.get("attachments", [])
    item["attachments"] = [a for a in links(body, response.url)
                           if re.search(r"/(?:news\.release|news\.release/archives|news\.release/pdf)/"
                                        r"(?:cpi|empsit)(?:\.[a-z0-9]+)*\.(?:htm|pdf)$", a["url"])]
    for attachment in catalog_files:
        if not any(a["url"] == attachment["url"] for a in item["attachments"]):
            item["attachments"].append(attachment)
    lines = re.split(r"(?<=[.?!])\s+", " ".join(prose.split()))
    for field, regex in (("revisions", r"revis(?:ion|ed)"), ("adjustment", "seasonally adjusted"),
                         ("yoy", "12.month|over the year"), ("mom", (r"over the month|in (?:January|February|"
                          "March|April|May|June|July|August|September|October|November|December)"))):
        item[field] = [s for s in lines if re.search(regex, s, re.IGNORECASE)]
    run.add(response.url, content=content, kind="dataset" if tables and not prose else "article", tables=tables, **item)


async def _bls_pdf(run, url):
    """Explicit report lookup only. Never substitute today's PDF for an archived release."""
    from collector.expansion import pdf_sample

    run.stats["attempted"] += 1
    page = await run.fetch(url, "attachment", allowed=lambda t: t == url,
                           types={"application/pdf"}, max_bytes=pdf_sample.MAX_BYTES, timeout=90)
    if not page:
        return
    try:
        result = await pdf_sample.sample(page.body, full=True)
    except (OSError, ValueError) as exc:
        reason = str(exc) if str(exc) in ("invalid_pdf", "pdf_incomplete", "pdf_no_text",
                                         "pdf_timeout", "pdf_unreadable") else "pdf_worker_failed"
        run.error("attachment", reason, url, page.status)
        return
    first = " ".join(result["pages"][0]["text"].split())
    title = BLS_PDFS[url]
    match = re.search(r"\b" + re.escape(title) + r"\s*[-–—:]\s*([A-Za-z]+)\s+(20\d\d)\b", first, re.I)
    if not match or not (month := MONTHS.get(match[1][:3].lower())) or len(first) < 200:
        run.error("attachment", "unexpected_report", url, page.status)
        return
    period = f"{match[2]}-{month:02d}"
    run.add(url, f"{title} — {period}", "\n\n".join(p["text"] for p in result["pages"]),
            period=period, event_key=period, credit="U.S. Bureau of Labor Statistics",
            article_format="pdf", attachments=[{"url": url, "type": "pdf", "page_count": result["page_count"]}],
            **_release_time(first))


def _bls_links(page):
    """Only return the two current series, never arbitrary links from a directory."""
    result = {}
    for link in links(html(page.text), page.url):
        target = link["url"]
        match = re.fullmatch(r"https://www\.bls\.gov/news\.release/(cpi|empsit)\.(toc|nr0)\.htm", target)
        if match:
            result[match[1], match[2]] = target
        elif target in BLS_PDFS:
            key = target.rsplit("/", 1)[1].removesuffix(".pdf")
            result[key, "pdf"] = target
    return result


async def _bls_directory(run):
    page = await run.fetch(BLS_DIRECTORY, "index", allowed=lambda u: u == BLS_DIRECTORY)
    if not page:
        return {}
    index = _bls_links(page)
    current = {}
    # Prefer a series listed under Latest Releases when the batch is capped at one.
    order = [key for key, kind in index if kind in ("toc", "nr0")]
    for key in dict.fromkeys([*order, *BLS_FEEDS]):
        if run.reader.stopped:
            break
        report = index.get((key, "nr0"))
        pdf = index.get((key, "pdf"))
        toc = index.get((key, "toc"))
        if not report and toc:
            section = await run.fetch(toc, "index", allowed=lambda u, toc=toc: u == toc)
            if not section:
                continue
            entries = _bls_links(section)
            report = entries.get((key, "nr0"))
            pdf = entries.get((key, "pdf"), pdf)
        if not report:
            run.error("index", "missing_" + key, toc or page.url)
            continue
        item = {"title": BLS_TITLES[key], "feed_channel": "bls_" + key}
        if pdf:
            item["attachments"] = [{"url": pdf, "label": "PDF"}]
        current[report] = item
    return current


async def _bls_feeds(run):
    items = {}
    for key, index in BLS_FEEDS.items():
        if run.reader.stopped:
            break
        page = await run.fetch(index, "index", allowed=lambda u, index=index: u == index)
        if not page:
            continue
        found = feed_items(page.text, lambda u: run.allowed(u) and u not in BLS_PDFS
                           and ("/" + key + ".nr0.htm" in u or "/archives/" + key + "_" in u))
        if not found:
            run.error("index", "empty_index", index)
        for target, item in found.items():
            items.setdefault(target, {**item, "feed_channel": "bls_" + key})
    return dict(sorted(items.items(), key=lambda x: x[1].get("feed_published_at", ""), reverse=True))


async def _bls_items(run, items, seen):
    refused = run.reader.stopped
    for target, item in items.items():
        if run.stats["attempted"] >= run.limit:
            break
        if target in seen:
            continue
        seen.add(target)
        run.stats["attempted"] += 1
        item["credit"] = "U.S. Bureau of Labor Statistics"
        if not run.details or refused:
            if refused:
                run.stats["skipped_after_refusal"] += 1
            run.add(target, kind="lead", **item)
            continue
        page = await run.fetch(target, allowed=lambda t, target=target: t == target)
        if page:
            _bls_report(run, page, item)
            # Atom links are dated by publication day, not the observation month.
            if target.endswith(".nr0.htm") and item.get("article_published_at") and item.get("period"):
                day = datetime.fromisoformat(item["article_published_at"]).strftime("%m%d%Y")
                key = item.get("feed_channel", "").removeprefix("bls_")
                if key:
                    seen.add(f"https://www.bls.gov/news.release/archives/{key}_{day}.htm")
        else:
            refused = run.reader.stopped or run.errors[-1]["status"] in (401, 403, 405, 429)
            if item["title"]:
                run.add(target, kind="lead", lead_reason=run.errors[-1]["reason"], **item)
    return refused


async def bls(run, url):
    if url in BLS_PDFS:
        if run.details:
            await _bls_pdf(run, url)
        else:
            run.add(url, BLS_PDFS[url], kind="lead", lead_reason="index_only")
        return
    seen = set()
    if url:
        await _bls_items(run, {url: {"title": ""}}, seen)
        return
    # The comparison tool has a one-request budget. Keep its existing Atom target.
    activity = network.current()
    current = {} if activity and activity.probe else await _bls_directory(run)
    if run.details:
        refused = await _bls_items(run, current, seen)
        if refused or run.stats["attempted"] >= run.limit:
            return
    feeds = await _bls_feeds(run)
    if not run.details:
        # Prefer dated archive links on index-only runs, with the directory as a fallback.
        dated = {item["feed_channel"] for item in feeds.values()}
        feeds.update({u: i for u, i in current.items() if i["feed_channel"] not in dated})
    await _bls_items(run, feeds, seen)


def sec_agent():
    agent = os.getenv("HOTDAY_SEC_USER_AGENT", "").strip()
    if (agent.isascii() and agent.isprintable() and len(agent) <= 200 and
            re.fullmatch(r".+\s+[^\s@]+@[^\s@]+\.[^\s@]+", agent)):
        return agent
    return ""


def _filings(page, cik, allowed):
    data = json.loads(page.text)
    files = data["filings"]["recent"]
    if str(data["cik"]).lstrip("0") != cik:
        raise ValueError("Issuer mismatch")
    for i, form in enumerate(files["form"]):
        if form not in ("10-Q", "10-K", "8-K", "10-K/A", "10-Q/A", "8-K/A"):
            continue
        accession = files["accessionNumber"][i]
        if not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession):
            continue
        prefix = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/"
        target = prefix + files["primaryDocument"][i]
        if not allowed(target):
            continue
        stamp = published(files["acceptanceDateTime"][i]) or published(files["filingDate"][i])
        yield target, {"title": f"{data['name']} {form} — {accession}", "credit": data["name"],
                       "publisher": "sec_cik_" + cik, "cik": cik.zfill(10), "form": form,
                       "accession": accession, "file_number": files["fileNumber"][i],
                       "period": files["reportDate"][i], "filing_date": files["filingDate"][i],
                       "attachments": [{"type": "filing_index", "url": prefix + accession + "-index.html"},
                                       {"type": "primary_document", "url": target}], **stamp}


def _filing_details(page, item):
    doc = html(page.text)
    units = {x.get("id"): clean(x) for x in doc.find_all(["xbrli:unit", "unit"], id=True)}
    periods = {x.get("id"): clean(x.find(["xbrli:period", "period"]))
               for x in doc.find_all(["xbrli:context", "context"], id=True)}
    for tag in doc.select("script,style,header,footer,[hidden]") + doc.find_all(["ix:header", "ix:hidden"]):
        if tag.parent:
            tag.decompose()
    facts = []
    for value in doc.find_all("ix:nonfraction"):
        if not clean(value):
            continue
        facts.append({"name": value.get("name"), "value": clean(value), "sign": value.get("sign", ""),
                      "scale": value.get("scale", "0"), "unit": units.get(value.get("unitref")),
                      "context": value.get("contextref"), "period": periods.get(value.get("contextref"))})
    item["tables"] = [{"caption": "Inline XBRL", "rows": facts}] if facts else []
    prefix = page.url.rsplit("/", 1)[0] + "/"
    item["attachments"].extend({**a, "type": "exhibit"} for a in links(doc, page.url)
                               if re.fullmatch(re.escape(prefix) + r"[A-Za-z0-9_.-]+\.(?:htm|html|pdf)", a["url"])
                               and a["url"] != page.url)
    return doc.body.get_text("\n", strip=True) if doc.body else ""


async def sec(run, url):
    agent = sec_agent()
    if not agent:
        run.error("config", "missing_sec_user_agent", url or "https://data.sec.gov/submissions/")
        return
    headers = {"User-Agent": agent}
    issuers = (url.split("/")[6],) if url else CIKS
    filings = []
    blocked = False
    for cik in issuers:
        index = f"https://data.sec.gov/submissions/CIK{cik.zfill(10)}.json"
        page = await run.fetch(index, "index", allowed=lambda u, index=index: u == index, headers=headers,
                               max_bytes=4 * 1024**2, retries=0)
        if not page:
            if run.errors[-1]["status"] in (403, 429):
                blocked = True
                break
            continue
        try:
            filings.extend((link, item) for link, item in _filings(page, cik, run.allowed)
                           if not url or link == url)
        except (KeyError, ValueError, TypeError, IndexError, AttributeError):
            run.error("index", "invalid_submissions", index)
        await asyncio.sleep(0.2)
    filings.sort(key=lambda t: t[1].get("article_published_at") or t[1]["filing_date"], reverse=True)
    for target, item in filings[:run.limit]:
        run.stats["attempted"] += 1
        content = ""
        if run.details and not blocked:
            page = await run.fetch(target, headers=headers, allowed=lambda u, target=target: u == target,
                                   max_bytes=8 * 1024**2, timeout=20, retries=0)
            if page:
                content = _filing_details(page, item)
            else:
                blocked = run.errors[-1]["status"] in (403, 429)
            await asyncio.sleep(0.2)
        run.add(target, content=content, kind="article" if content else "lead", **item)
