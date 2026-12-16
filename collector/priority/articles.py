"""Release events, engineering posts and AI reporting."""

import json
import re
from collections import Counter
from datetime import datetime
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from collector import network
from collector.article_cleanup import feed_summary, strip_ads

from .common import clean, html, links, paragraphs, published, table_text, tables_of

INDEX = {
    "anthropic_engineering": "https://www.anthropic.com/engineering",
    "qwen": "https://qwen.ai/research/rss",
    "ars_ai": "https://arstechnica.com/ai/feed/",
}
UPDATES = "https://api-docs.deepseek.com/updates/"


def feed_items(text, allowed, *, excerpts=False):
    if re.search(r"<!DOCTYPE|<!ENTITY", text, re.IGNORECASE):
        return {}
    soup = BeautifulSoup(text, "xml")
    items = {}
    for item in soup.find_all(["item", "entry"]):
        link = item.find("link")
        if item.name == "entry":
            link = next((node for node in item.find_all("link", href=True)
                         if node.get("rel", "alternate") == "alternate" and allowed(node["href"])), None)
        url = link.get("href") if item.name == "entry" and link else clean(link)
        if allowed(url) and url not in items:
            stamp = published(clean(item.find("published" if item.name == "entry" else "pubDate")))
            if "article_published_at" in stamp:
                stamp["feed_published_at"] = stamp["article_published_at"]
            summary = feed_summary(clean(item.find("summary") or item.description or item.find("content")))
            if excerpts:
                encoded = item.find(lambda n: n.name == "encoded"
                                    and n.namespace == "http://purl.org/rss/1.0/modules/content/")
                excerpt = feed_summary(clean(encoded))
                if len(excerpt) > len(summary):
                    summary = excerpt
            items[url] = {"title": clean(item.title), "credit": clean(item.find("creator")),
                          "summary": summary, **stamp}
    return items


def engineering_items(text, allowed):
    items = {}
    # Image-only cards can precede the real headline for the same article.
    for a in html(text).select("a[href]"):
        target = a["href"]
        if target.startswith("/") and not target.startswith("//"):
            target = "https://www.anthropic.com" + target
        if allowed(target):
            entry = items.setdefault(target, {"title": ""})
            if not entry["title"] and clean(a).lower() != "read more":
                entry["title"] = clean(a)
    return items


def _restricted(doc):
    return (doc.select_one('.paywall, .subscription-wall, [data-paywall], .piano-paywall')
            or doc.select_one('.subscriber-only, .premium-content, #paywall, [itemprop="isAccessibleForFree"][content="false" i]')
            or any(re.search(r'"isAccessibleForFree"\s*:\s*"?false', script.get_text(), re.IGNORECASE)
                   for script in doc.select('script[type="application/ld+json"]')))


def _qwen_fields(doc, refs):
    cards = [r["url"] for r in refs if re.fullmatch(
        r"https://huggingface\.co/Qwen/[a-zA-Z0-9_.-]+/?", r["url"])]
    fields = {"model_cards": cards, "model_ids": [x.rstrip("/").split("/")[-1] for x in cards]}
    for key, pattern in {"weights": r"weights?|safetensors", "license": r"licen[cs]e",
                         "context_window": r"context (?:length|window)", "evaluation": r"benchmark|evaluation"}.items():
        fields[key] = [clean(p) for p in doc.select("p,li,tr") if re.search(pattern, clean(p), re.IGNORECASE)]
    return fields


def _ars_fields(body):
    for p in body.select("p"):
        if re.search(r"originally (?:appeared|published)|republished (?:from|with)", clean(p), re.IGNORECASE):
            src = next(links(p, "https://arstechnica.com/"), None)
            if src and urlsplit(src["url"]).hostname != "arstechnica.com":
                return {"report_type": "reprint", "original_url": src["url"],
                        "publisher": urlsplit(src["url"]).hostname.removeprefix("www.")}
            return {"report_type": "reprint"}
    return {"report_type": "editorial"}


def _parse_post(source, item, response, *, public_html=None):
    doc = html(response.text if public_html is None else public_html)
    headline = clean(doc.h1) or item.get("title") or clean(doc.title)
    item["title"] = headline
    stamp = doc.select_one('meta[property="article:published_time"]')
    date = doc.select_one('time[datetime]')
    if source == "anthropic_engineering" and date:
        stamp = None  # This site also renders date-only values as midnight in the OG tag.
    when = published(stamp.get("content") if stamp else date.get("datetime") if date else "")
    if when:
        item.pop("article_published_at", None)
        item.pop("article_date", None)
        item.update(when)
    if _restricted(doc):
        return "restricted"
    strip_ads(doc)
    for node in doc.select("script,style,aside,nav,footer,[hidden],.related,.comments"):
        node.decompose()
    body = doc.select_one({
        "anthropic_engineering": 'article div[class*="_body"], article .article-body',
        "qwen": ("article.post-single .post-content" if item.get("archived") or public_html is not None else
                 "article, main .markdown-body, .blog-content"),
        "ars_ai": "article .post-content, article .article-content, article .entry-content",
    }[source])
    if source == "ars_ai" and not body:
        body = doc.select_one(".post-content")
    if source == "ars_ai" and body and (article := body.find_parent("article")):
        # The same story resumes in a sibling container after each interlude.
        blocks = [node for node in article.select(".post-content")
                  if node.find_parent("article") is article and not node.find_parent(class_="post-content")]
        if len(blocks) > 1:
            body = doc.new_tag("div")
            for node in blocks:
                body.append(node.extract())
    if not body or not body.select_one("p, pre, li"):
        return "missing_text"
    if item.get("summary") and clean(body) == item["summary"]:
        return "missing_text"
    item["tables"] = tables_of(body)
    item["content"] = "\n\n".join(filter(None, (paragraphs(body), table_text(item["tables"]))))
    item["attachments"] = list(links(body, response.url, "img[src], video[src], a[href$='.pdf']"))
    item["references"] = list(links(body, response.url))
    if source == "qwen":
        item.update(_qwen_fields(body, item["references"]))
    if source == "ars_ai":
        item.update(_ars_fields(body))
        byline = doc.select_one('meta[name="author"]')
        item["credit"] = (item.get("credit") or (byline and byline.get("content"))
                          or clean(doc.select_one('[rel="author"], .byline .author, '
                                                  'article a[href^="https://arstechnica.com/author/"]')))
    if source == "anthropic_engineering":
        item["model_versions"] = list(dict.fromkeys(re.findall(
            r"Claude (?:Opus|Sonnet|Haiku) \d+(?:\.\d+)?", item["content"])))
        item["code_blocks"] = [p.get_text().strip() for p in body.select("pre")]
    return None if item["content"] else "missing_text"


def _refused(run):
    error = run.errors[-1]
    return (run.reader.stopped or error["status"] in (401, 403, 405, 429, 451)
            or error["reason"] in ("challenge", "login_required", "access_denied"))


async def _qwen_public(run, item, page):
    # Same public document as the blog reader. The original URL remains the article identity.
    slug = item["post_id"]
    endpoint = f"https://qwen.ai/api/v2/article/?language=en-US&path={slug}&type=qwen_ai"
    result = await run.fetch(endpoint, allowed=lambda u: u == endpoint)
    if not result:
        item["lead_reason"] = run.errors[-1]["reason"]
        return None  # The request failure is already recorded by Run.fetch.
    try:
        envelope = json.loads(result.text)
    except (ValueError, RecursionError):
        envelope = None
    data = envelope.get("data") if isinstance(envelope, dict) else None
    if (not isinstance(data, dict) or envelope.get("success") is not True
            or data.get("type") != "qwen_ai" or data.get("language") != "en-US"
            or data.get("path") != slug or not isinstance(data.get("content"), str)):
        return "invalid_public_article"
    candidate = dict(item)
    reason = _parse_post("qwen", candidate, page, public_html=data["content"])
    if reason:
        return reason
    body = candidate["content"]
    if len(body) < 300 or len(body.split("\n\n")) < 2 or body.strip() == item.get("summary"):
        return "missing_text"
    item.update(candidate, detail_source="qwen_public_article")
    run.stats["public_articles"] += 1
    return None


async def news(run, url):
    if url:
        items = {url: {"title": ""}}
    else:
        index = INDEX[run.source]
        page = await run.fetch(index, "index", allowed=lambda t: t.rstrip("/") == index.rstrip("/"))
        if not page:
            return
        if run.source == "anthropic_engineering":
            items = engineering_items(page.text, run.allowed)
        elif run.source == "qwen":
            items = feed_items(page.text, lambda u: run.allowed(u) and u.startswith("https://qwen.ai/"))
        else:
            items = feed_items(page.text, run.allowed, excerpts=run.source == "ars_ai")
        if not items:
            run.error("index", "empty_index", page.url)
    blocked = False
    for target, item in list(items.items())[:run.limit]:
        run.stats["attempted"] += 1
        item["source_record"] = {"hot_url":target, **{k:v for k,v in item.items()
                                  if k in ("title","article_date","article_published_at","feed_published_at","credit")}}
        if run.recent is not None and (saved := run.recent.lookup(item["source_record"], run.stats)):
            run.rows.append(saved)
            run.stats["article"] += 1
            continue
        if run.source == "anthropic_engineering":
            item.update(publisher="Anthropic", credit="Anthropic")
        if run.source == "qwen":
            # The official archive stopped publishing in 2025. Never substitute it for a current release.
            if target.startswith("https://qwenlm.github.io/"):
                item.update(credit="Qwen Team", post_id=target.rstrip("/").rsplit("/", 1)[1],
                            feed_channel="qwen_archive", archived=True)
            else:
                item.update(credit="Qwen Team", post_id=target.split("id=")[1], feed_channel="qwen_research")
        if run.source == "ars_ai":
            item["feed_channel"] = "ars_ai"
            if not url and (not run.details or not network.publisher_node("ars_ai")):
                item.update(kind="lead", report_type="unverified", lead_reason="rss_only")
                run.add(target, **item)
                continue
        if blocked and run.source == "qwen":
            item["lead_reason"] = "skipped_after_refusal"
            run.stats["skipped_after_refusal"] += 1
        if (run.details or url) and not blocked:
            if run.source == "qwen":
                response = await run.fetch(target, allowed=lambda u, target=target: u.rstrip("/") == target.rstrip("/"))
            else:
                response = await run.fetch(target)
            if response:
                problem = _parse_post(run.source, item, response)
                if (run.source == "qwen" and not item.get("archived") and problem == "missing_text"
                        and re.search(r'"renderMode"\s*:\s*"CSR"', response.text)):
                    problem = await _qwen_public(run, item, response)
                    if item.get("lead_reason"):
                        blocked = _refused(run)
                if problem:
                    run.error("parse", problem, response.url, response.status)
                target = response.url
            else:
                error = run.errors[-1]
                blocked = _refused(run)
                if run.source == "ars_ai" and error["reason"] in (
                        "subpool_unconfigured", "subpool_auth", "subpool_connect", "timeout", "network"):
                    blocked = True
                if url and not item.get("title"):
                    # A failed lookup has no feed fields. Preserve the actual request error alone.
                    continue
        if not item.get("content"):
            item["kind"] = "lead"
            if run.details and run.errors and not item.get("lead_reason"):
                item["lead_reason"] = run.errors[-1]["reason"]
            if run.source == "ars_ai":
                item["report_type"] = "unreadable" if run.details else "unverified"
        run.add(target, **item)


def _events(doc, allowed):
    """The date heading can cover multiple independent h3 announcements."""
    root = doc.select_one("article .markdown") or doc.select_one("article")
    if not root:
        return
    for node in root.select(".hash-link"):
        node.decompose()
    dates = {}
    for a in links(doc, UPDATES):
        hit = re.search(r"/news/news(\d{6})/?$", a["url"])
        if hit and allowed(a["url"]):
            dates[hit[1]] = a["url"]
    stamp = ""
    entries = []
    for heading in root.select("h2, h3"):
        if heading.name == "h2":
            match = re.search(r"20\d\d-\d\d-\d\d", clean(heading))
            stamp = published(match[0]).get("article_date") if match else ""
            continue
        if stamp:
            entries.append((stamp, heading))
    counts = Counter(date for date, _ in entries)
    for stamp, heading in entries:
        siblings = []
        for tag in heading.find_next_siblings():
            if tag.name in ("h2", "h3"):
                break
            siblings.append(str(tag))
        section = html("".join(siblings))
        href = next((a["url"] for a in links(section, UPDATES)
                     if allowed(a["url"]) and "/news/" in a["url"]), None)
        if not href and counts[stamp] == 1:
            href = dates.get(stamp[2:].replace("-", ""))
        yield stamp, heading, section, href


def _change(run, url, title, stamp, body, key, log=None):
    tables = tables_of(body)
    content = "\n\n".join(filter(None, (paragraphs(body), table_text(tables))))
    raw = clean(log) if log else ""
    refs = list(links(body, url))
    if log:
        refs.extend(a for a in links(log, UPDATES) if a not in refs)
    versions = list(dict.fromkeys(re.findall(
        r"\bDeepSeek[- ](?:[VR]\d[\w.-]*|chat|reasoner|flash|coder)\b", f"{title} {raw} {content}", re.IGNORECASE)))
    run.add(url, title, content, credit="DeepSeek", event_key=key, article_date=stamp,
            version=title, model_versions=versions, change_log=raw,
            pricing_links=[x["url"] for x in refs if "pric" in x["url"]],
            references=refs, tables=tables, attachments=list(links(body, url, "img[src],video[src]")))


async def deepseek(run, url):
    if url and "/news/" in url:
        run.stats["attempted"] += 1
        page = await run.fetch(url)
        if not page:
            return
        doc = html(page.text)
        body = doc.select_one("article .markdown") or doc.select_one("article")
        if not body:
            run.error("parse", "missing_text", page.url)
            return
        code = url.rstrip("/").split("news")[-1]
        try:
            date = datetime.strptime(code, "%y%m%d").date().isoformat() if len(code) == 6 else ""
        except ValueError:
            date = ""
        _change(run, page.url, clean(body.h1), date, body, code)
        return
    page = await run.fetch(url or UPDATES, "index", allowed=lambda t: t.rstrip("/") == UPDATES.rstrip("/"))
    if not page:
        return
    for stamp, heading, section, link in _events(html(page.text), run.allowed):
        if run.stats["attempted"] >= run.limit:
            break
        run.stats["attempted"] += 1
        key = link.rstrip("/").split("news")[-1] if link else stamp + ":" + (heading.get("id") or clean(heading))
        title = clean(heading)
        if not run.details:
            run.add(link or page.url, title, kind="lead", credit="DeepSeek", event_key=key, article_date=stamp)
            continue
        body = None
        if link:
            article = await run.fetch(link)
            if article:
                doc = html(article.text)
                body = doc.select_one("article .markdown") or doc.select_one("article")
                if not body or not paragraphs(body):
                    run.error("parse", "missing_text", article.url)
                    body = None
        if body:
            _change(run, link, clean(body.h1) or title, stamp, body, key, section)
        else:
            _change(run, page.url, title, stamp, section, key)
