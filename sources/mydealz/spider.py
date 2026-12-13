"""mydealz community deals, with the site's own temperature as heat."""
import json
import math

from curl_cffi import requests
from lxml import html

URL = "https://www.mydealz.de/"
DEAL_BASE = "https://www.mydealz.de/deals/"
CARD_COMPONENT = "ThreadMainListItemNormalizer"
FIELD = "thread"


def extract_threads(text):
    """Collect the thread objects embedded in the list cards' data-vue3 JSON."""
    doc = html.fromstring(text)
    threads = []
    for node in doc.xpath("//*[@data-vue3]"):
        raw = node.get("data-vue3")
        if not raw or CARD_COMPONENT not in raw:
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        if payload.get("name") != CARD_COMPONENT:
            continue
        thread = (payload.get("props") or {}).get(FIELD)
        if isinstance(thread, dict):
            threads.append(thread)
    return threads


def parse_page(text):
    rows, seen = [], set()
    for thread in extract_threads(text):
        if thread.get("type") != "Deal":
            continue
        thread_id = thread.get("threadId")
        slug = " ".join(str(thread.get("titleSlug") or "").split())
        title = " ".join(str(thread.get("title") or "").split())
        if not thread_id or not slug or not title:
            continue
        temperature = thread.get("temperature")
        if type(temperature) not in (int, float) or not math.isfinite(temperature):
            continue
        link = "%s%s-%s" % (DEAL_BASE, slug.strip("-"), thread_id)
        if link in seen:
            continue
        seen.add(link)
        rows.append({"title": title, "url": link, "hotScore": temperature})
        if len(rows) == 30:
            break
    if not rows:
        raise ValueError("mydealz: no community deals found")
    return rows


def get_data():
    response = requests.get(URL, timeout=25, impersonate="chrome")
    response.raise_for_status()
    return parse_page(response.content.decode("utf-8"))
