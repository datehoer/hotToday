"""Prefer KDS's own ranking. Its new public forum exposes replies, not a daily chart."""
import os
import re
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urljoin, urlsplit
from zoneinfo import ZoneInfo

from curl_cffi import requests
from lxml import html

HOME = "https://club.kdslife.com/new/home"
HOT = "https://club.kdslife.com/index.php?c=right/right&m=right_hot"
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _thread(href):
    link = urlsplit(urljoin(HOME, href))
    if link.netloc != "club.kdslife.com" or link.scheme not in ("http", "https"):
        return None
    if link.path == "/new/thread/detail":
        ids = parse_qs(link.query).get("tid", [])
        return ids[0] if len(ids) == 1 and ids[0].isdecimal() else None
    old = re.fullmatch(r"/t_(\d+)(?:_\d+)?\.html", link.path)
    return old[1] if old else None


def _topic(tid, title, replies, basis):
    return {"url": f"https://club.kdslife.com/new/thread/detail?tid={tid}",
            "title": title, "hotScore": replies, "ranking": basis}


def parse_hot(payload):
    periods = ("day", "week", "month")
    if not isinstance(payload, dict) or not any(period in payload for period in periods):
        raise ValueError("KDS: expected ranking sections")
    for period in periods:
        markup = payload.get(period)
        if not markup or not markup.strip():
            continue
        items = {}
        for a in html.fromstring(markup).cssselect("a[href]"):
            tid = _thread(a.get("href"))
            title = " ".join(a.text_content().split())
            if tid and title and tid not in items:
                items[tid] = _topic(tid, title, 0, period)
        if items:
            return list(items.values())
    return []


def _recent(stamp, now):
    # KDS omits the year on recent posts. Try the previous year for New Year's Day.
    values = [stamp] if len(stamp) == 16 else [f"{year}-{stamp}" for year in (now.year, now.year - 1)]
    for value in values:
        try:
            posted = datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=SHANGHAI)
        except ValueError:
            continue
        if now - timedelta(hours=24) <= posted <= now:
            return True
    return False


def parse_active(text, now):
    """Rank only posts created in the last 24h on the current latest-replies page."""
    now = now.astimezone(SHANGHAI).replace(second=0, microsecond=0)
    items = {}
    for row in html.fromstring(text).cssselect(".list-item[id^='topic-']"):
        if row.cssselect(".pin"):
            continue
        links = row.cssselect(".subject a[href]")
        stamps = row.cssselect(".content-middle-left > div:last-child")
        counts = row.cssselect('.bottom-left-item img[alt="msgNum"] + span')
        if not links or not stamps or not counts:
            continue
        tid = _thread(links[0].get("href"))
        title = " ".join(links[0].text_content().split())
        count = counts[0].text_content().strip().replace(",", "")
        if (not tid or row.get("id") != "topic-" + tid or tid in items or not title
                or not count.isdecimal() or not _recent(stamps[0].text_content().strip(), now)):
            continue
        items[tid] = _topic(tid, title, int(count), "active_replies_24h")
    if not items:
        raise ValueError("KDS: no recent threads with reply counts on the public forum")
    return sorted(items.values(), key=lambda item: item["hotScore"], reverse=True)


def _render_home():
    from patchright.sync_api import sync_playwright

    def load_forum(route):
        request = route.request
        target = urlsplit(request.url)
        if (target.scheme == "https" and target.netloc in ("club.kdslife.com", "apiv2.kdslife.com")
                and request.resource_type in ("document", "script", "fetch", "xhr", "stylesheet")):
            route.continue_()
        else:
            route.abort()

    with sync_playwright() as browser_api:
        browser = browser_api.chromium.launch(
            executable_path=os.getenv("CHROME_PATH"), headless=True, timeout=12000)
        try:
            page = browser.new_page(locale="zh-CN", timezone_id="Asia/Shanghai")
            page.route("**/*", load_forum)
            page.goto(HOME, wait_until="domcontentloaded", timeout=18000)
            page.locator(".list-item:not(:has(.pin)) .subject a[href]").first.wait_for(
                state="attached", timeout=15000)
            return page.content()
        finally:
            browser.close()


def get_kuandaishan_data():
    response = requests.post(HOT, json={"c": "right/right", "m": "right_hot"}, timeout=10)
    rows = []
    if response.status_code not in (404, 410):
        response.raise_for_status()
        rows = parse_hot(response.json())
    if not rows:
        rows = parse_active(_render_home(), datetime.now(SHANGHAI))
    return {"data": rows}
