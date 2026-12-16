"""Collect a registered expansion source, keeping failed discovery and failed details distinct."""

from collections import Counter

from lxml import etree

from collector import news_reader, transport

from . import articles, datasets, nature_metadata
from .sources import SITES, SOURCES, accepts, disabled_reason, endpoints

__all__ = ["SOURCES", "accepts", "collect"]


class _Run:
    def __init__(self, source, limit, details):
        self.source = source
        self.limit = limit
        self.details = details
        self.recent = None
        self.research_pdf = False
        self.reader = news_reader.NewsReader(source)
        self.rows = []
        self.errors = []
        self.stats = Counter(attempted=0, article=0, lead=0, dataset=0, missing_text=0)

    def error(self, stage, reason, url, status=None):
        self.errors.append({"stage": stage, "reason": reason, "url": url, "status": status})
        self.stats[reason] += 1

    async def fetch(self, url, *, stage, allowed, **options):
        try:
            return await self.reader.fetch(url, allowed=allowed, stage=stage, **options)
        except transport.FetchError as exc:
            self.error(stage, exc.reason, exc.url or url, exc.status)
            return None

    def add(self, row):
        self.stats["attempted"] += 1
        if not row.get("hot_label"):
            self.error("parse", "missing_title", row["hot_url"])
            return
        key = self.source
        publisher = "Anthropic" if key == "anthropic_research" else key
        item = {
            "source": key, "article_kind": "lead", "content": "", "article_credit": "",
            "original_url": row["hot_url"], "original_publisher": publisher,
            "tables": [], "attachments": [], **row,
        }
        if not (item.get("article_published_at") or item.get("article_date")):
            self.stats["missing_date"] += 1
        self.stats[item["article_kind"]] += 1
        self.rows.append(item)


async def _discover(run):
    items = {}
    for endpoint in endpoints(run.source):
        allowed = {endpoint}
        response = await run.fetch(endpoint, stage="index", allowed=allowed.__contains__,
                                   max_bytes=4 * 1024 * 1024)
        if response is None:
            if run.reader.stopped:
                break
            continue
        if run.source == "mas" and articles.mas_maintenance(response.text):
            run.error("index", "maintenance", endpoint, response.status)
            continue
        try:
            if run.source == "esa":
                entries = articles.esa_items(response.body)
            elif run.source == "mistral" or SITES[run.source].kind == "feed":
                entries = articles.feed_items(run.source, response.body, details=run.details)
            else:
                entries = articles.html_items(run.source, response.url, response.text)
            found = False
            for row in entries:
                items.setdefault(row["hot_url"], row)
                found = True
            if not found:
                reason = "maintenance" if "<title>maintenance</title>" in response.text.lower() else "empty_index"
                run.error("index", reason, endpoint)
        except (ValueError, TypeError, etree.XMLSyntaxError, RecursionError):
            run.error("index", "invalid_index", endpoint)
    if run.source == "meti":
        return dict(sorted(items.items(), key=lambda item: item[1].get("article_date", ""), reverse=True))
    if run.source == "rbi":
        # A single annual issue has 25+ chapters. Give three of every four slots to current notices.
        annual = [u for u in items if "AnnualReportPublications" in u]
        news = [u for u in items if "BS_PressReleaseDisplay" in u]
        annual_slots = max(run.limit // 4, run.limit - len(news))
        notice_slots = max(run.limit - annual_slots, run.limit - len(annual))
        return {u:items[u] for u in news[:notice_slots]+annual[:annual_slots]}
    return items


async def _articles(run, url):
    source = run.source
    # Even when authorized, CNA supplies RSS metadata only. A direct lookup
    # must match a current feed item and must not request the article.
    if url and source != "cna" and run.details:
        items = {url: {"hot_url": url}}
    else:
        items = await _discover(run)
    blocked = run.reader.stopped
    candidates = {u:r for u,r in items.items() if not url or u == url}
    order = list(candidates)[:run.limit]
    cached = {}
    for target in order:
        row = candidates[target]
        row["source_record"] = {k:v for k,v in row.items() if k in (
            "hot_label","hot_url","article_published_at","article_date","article_credit","doi"
        )}
        if run.recent is not None and not row.get("restricted_feed_item") and not row.get("content"):
            if saved := run.recent.lookup(row["source_record"], run.stats):
                cached[target] = saved
    selected = run.recent.select([u for u in order if u not in cached]) if run.recent else order
    for target in selected + [u for u in order if u not in selected]:
        row = candidates[target]
        if target in cached:
            run.add(cached[target])
            continue
        if SITES[source].kind=="feed":
            row["feed_channel"]=source
        if source == "meti" and target.startswith("https://www.meti.go.jp/press/"):
            row["language"] = "ja"
        if row.get("restricted_feed_item"):
            run.error("detail", "restricted", target)
        elif target not in selected and not row.get("content"):
            row["lead_reason"] = "deferred"
            run.stats["deferred"] += 1
        elif run.research_pdf and not url:
            row["lead_reason"] = "metadata_only"
        elif run.details and source != "cna" and not blocked and not row.get("content"):
            response = await run.fetch(target, stage="detail", allowed=lambda u: accepts(source, u),
                                       max_bytes=4 * 1024 * 1024)
            if response:
                details, reason = articles.extract(source, response.url, response.text)
                if reason:
                    run.error("detail", reason, target, response.status)
                    row["lead_reason"] = reason
                    if reason == "restricted":
                        row["access"] = "restricted"
                    if reason in ("maintenance", "unavailable"):
                        blocked = True
                if "article_published_at" in details:
                    row.pop("article_date", None)
                elif "article_date" in details and "article_published_at" in row:
                    details.pop("article_date")
                if response.url!=target:
                    row["discovery_url"]=target
                row.update(details, hot_url=response.url)
            else:
                # A publisher-wide refusal or login redirect should not trigger
                # another 24 requests. Other independent detail errors remain visible.
                last = run.errors[-1]
                row["lead_reason"] = last["reason"]
                blocked = (run.reader.stopped or
                           last["status"] in (401, 403, 405, 429) or
                           last["reason"] in ("non_public_address", "route_rejected", "identity_redirect"))
        elif blocked:
            run.stats["skipped_after_refusal"] += 1
            row["lead_reason"] = "skipped_after_refusal"
        run.add(row)
    if run.recent:
        positions = {u: i for i, u in enumerate(order)}
        run.rows.sort(key=lambda r: positions[r.get("discovery_url") or r["hot_url"]])


_DATASETS = {"hkexnews": datasets.hkexnews, "bcb": datasets.bcb,
             "artificial_analysis": datasets.artificial_analysis}


async def collect(source: str, *, limit: int = 25, url: str | None = None,
                  board: list[dict] | None = None, include_details: bool = True, recent=None, research_pdf=False
                  ) -> tuple[list[dict], dict]:
    run = _Run(source, 1 if url is not None else limit, include_details)
    run.research_pdf = research_pdf and source == "nature_research"
    run.recent = recent if include_details and not url else None
    if source not in SOURCES or (url is not None and not accepts(source, url)):
        run.error("route", "route_rejected", url or "")
    elif disabled_reason(source):
        run.error("config", "authorization_required", url or "")
    elif limit > 0:
        await _DATASETS.get(source, _articles)(run, url)
        if source in nature_metadata.TYPES and not url and include_details:
            await nature_metadata.supplement(run)
        if not run.rows and not run.errors:
            run.error("index", "empty_result", url or endpoints(source)[0])
    return run.rows, {**run.stats, "errors": run.errors}
