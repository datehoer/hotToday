"""Structured source records. A PDF sample never becomes a complete article."""

import json
import os
from datetime import datetime
from decimal import Decimal
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from . import pdf_sample
from .common import published
from .sources import accepts, endpoints


async def _records(run, endpoint, key, **kwargs):
    response = await run.fetch(endpoint, stage="index", allowed=lambda u: u == endpoint, **kwargs)
    if response is None:
        return []
    try:
        result = json.loads(response.text)
        if not isinstance(result, dict) or not isinstance(result.get(key), list):
            raise TypeError
        return [r for r in result[key] if isinstance(r, dict)]
    except (ValueError, TypeError, RecursionError):
        run.error("index", "invalid_dataset", endpoint)
        return []


def _table(caption, data):
    rows = [list(data), [str(v) for v in data.values()]]
    return {
        "content": caption + "\n" + "\n".join(" | ".join(row) for row in rows),
        "tables": [{"caption": caption, "rows": rows}],
        "article_kind": "dataset",
    }


async def bcb(run, url):
    statements, history = endpoints("bcb")
    announcements = await _records(run, statements, "conteudo")
    if not announcements:
        return
    details = await _records(run, history, "conteudo") if run.details else []
    rates = {}
    for record in details:
        n, rate = record.get("NumeroReuniaoCopom"), record.get("MetaSelic")
        if isinstance(n, (int, float)) and isinstance(rate, (int, float)):
            rates[n] = record
    for record in announcements[:run.limit]:
        meeting = record.get("nro_reuniao")
        if not isinstance(meeting, int) or not isinstance(record.get("titulo"), str):
            run.error("index", "invalid_meeting", statements)
            continue
        date = published(record.get("dataReferencia"))
        target = url or "https://www.bcb.gov.br/controleinflacao/comunicadoscopom"
        row = {
            "hot_label": record["titulo"], "hot_url": target, "event_key": f"copom-{meeting}",
            "meeting_number": meeting, **date,
            "attachments": [{"type": "json", "url": statements}, {"type": "json", "url": history}],
        }
        current = rates.get(meeting)
        if current and date.get("article_date") == str(current.get("DataReuniaoCopom"))[:10]:
            data = {
                "Reunião Copom": meeting, "Data": date["article_date"],
                "Meta Selic (% a.a.)": current["MetaSelic"],
            }
            if current.get("DataInicioVigencia"):
                data["Início de vigência"] = str(current["DataInicioVigencia"])[:10]
            if previous := rates.get(meeting - 1):
                data["Meta anterior (% a.a.)"] = previous["MetaSelic"]
                change = Decimal(str(current["MetaSelic"])) - Decimal(str(previous["MetaSelic"]))
                data["Variação calculada (pontos-base)"] = change * 100
            row.update(_table(record["titulo"], data))
        elif run.details:
            run.error("detail", "missing_matching_rate", history)
        run.add(row)


async def artificial_analysis(run, url):
    endpoint, = endpoints("artificial_analysis")
    # Only the fixed API route is allowed, including on any redirect. A model
    # permalink is an identifier, never a destination for the API key.
    records = await _records(
        run, endpoint, "data", headers={"x-api-key": os.environ["ARTIFICIAL_ANALYSIS_API_KEY"].strip()},
        max_bytes=6 * 1024 * 1024, retries=0,
    )
    for record in records:
        slug, name, model_id = record.get("slug"), record.get("name"), record.get("id")
        if not all(isinstance(v, str) and v for v in (slug, name, model_id)):
            continue
        target = "https://artificialanalysis.ai/models/" + slug
        if not accepts("artificial_analysis", target) or (url and url.rstrip("/") != target):
            continue
        model = {"id": model_id, "name": name, "slug": slug}
        for group in ("model_creator", "pricing", "evaluations"):
            fields = record.get(group)
            if isinstance(fields, dict):
                model.update({f"{group}.{k}": v for k, v in fields.items()
                              if isinstance(v, (int, float, str))})
        for key in ("median_output_tokens_per_second", "median_time_to_first_token_seconds",
                    "median_time_to_first_answer_token", "release_date", "benchmark_version",
                    "provider", "context_window", "version"):
            if isinstance(record.get(key), (int, float, str)):
                model[key] = record[key]
        row = {"hot_url": target, "hot_label": name, "event_key": model_id,
               **published(record.get("updated_at"))}
        metrics = any(k.startswith(("pricing.", "evaluations.", "median_")) for k in model)
        if run.details and metrics:
            row.update(_table(name, model), model=model)
        elif run.details:
            run.error("parse", "missing_metrics", target)
        run.add(row)
        if len(run.rows) >= run.limit:
            return


def _disclosure(item, endpoint):
    path, title = item.get("webPath"), item.get("title")
    if not isinstance(path, str) or not isinstance(title, str) or not title.strip():
        return None
    try:
        target = urljoin(endpoint, path)
        stamp = datetime.strptime(item["relTime"], "%d/%m/%Y %H:%M")
    except (KeyError, TypeError, ValueError):
        return None
    if not accepts("hkexnews", target):
        return None
    stock = item.get("stock")
    securities = [s for s in stock if isinstance(s, dict)] if isinstance(stock, list) else []
    data = {
        "Stock code": ", ".join(str(s.get("sc", "")) for s in securities),
        "Issuer": ", ".join(str(s.get("sn", "")) for s in securities),
        "Headline category": item.get("lTxt") or item.get("sTxt") or "",
        "Release time (Hong Kong)": item["relTime"], "Language": "English",
    }
    headline = " ".join(title.split())
    return {
        "hot_label": headline, "hot_url": target, "disclosure_id": item.get("newsId"),
        "securities": securities, "disclosure_category": data["Headline category"],
        "article_published_at": stamp.replace(tzinfo=ZoneInfo("Asia/Hong_Kong")).isoformat(),
        "article_credit": data["Issuer"], **_table(headline, data),
    }


async def _filing(run, row):
    url = row["hot_url"]
    is_pdf = url.endswith(".pdf")
    response = await run.fetch(url, stage="detail", allowed=lambda u: u == url,
                               types={"application/pdf"} if is_pdf else {"text/html"},
                               max_bytes=pdf_sample.MAX_BYTES)
    if response is None:
        return
    if is_pdf:
        try:
            sample = await pdf_sample.sample(response.body)
        except (ValueError, OSError) as exc:
            run.error("attachment", str(exc) if isinstance(exc, ValueError) else "pdf_worker_failed", url)
            return
        chunks = [f"Page {p['page']}\n{p['text']}" for p in sample["pages"]]
        row["attachments"][0].update(page_count=sample["page_count"],
                                     pages=[p["page"] for p in sample["pages"]])
        row["content"] = "\n\n".join(filter(None, [row.get("content"), *chunks]))
        row["article_kind"] = "dataset"
        if not row.get("hot_label"):
            row["hot_label"] = " ".join(sample["pages"][0]["text"].split())[:160]
    else:
        soup = BeautifulSoup(response.text, "lxml")
        node = soup.select_one(".content .body")
        lines = list(node.stripped_strings) if node else []
        if len(lines) >= 2:
            row.update(hot_label=lines[0], article_kind="article", content="\n\n".join(lines[1:]))
        else:
            run.error("detail", "missing_text", url)


async def hkexnews(run, url):
    endpoint, = endpoints("hkexnews")
    records = await _records(run, endpoint, "newsInfoLst")
    seen = set()
    for item in records:
        row = _disclosure(item, endpoint)
        if not row or row["hot_url"] in seen or (url and row["hot_url"] != url):
            continue
        target = row["hot_url"]
        seen.add(target)
        row["attachments"] = [{"url": target, "type": target.rsplit(".", 1)[1]}]
        if not run.details:
            row.update(article_kind="lead", content="", tables=[])
        elif url:
            # A batch is a disclosure register. The expensive sample is opt-in per document.
            await _filing(run, row)
        run.add(row)
        if len(run.rows) >= run.limit:
            return
    if url and not run.rows and run.details:
        # Older notices may have rolled off the live register.
        row = {"hot_url": url, "attachments": [{"url": url, "type": url.rsplit(".", 1)[1]}]}
        await _filing(run, row)
        run.add(row)
