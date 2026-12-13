# -*- coding: utf-8 -*-
"""National Post。站点改成 WordPress 后 /feed/ 已失效 (301 回首页, 拿不到 RSS),
改抓站点自带的 WordPress REST API, 输出仍是 [{title, url, hotScore}] 列表。"""
import html
import re

from curl_cffi import requests

API = ("https://nationalpost.com/wp-json/wp/v2/posts"
       "?per_page=20&orderby=date&order=desc&_fields=link,title,date")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/117.0.0.0 Safari/537.36")
MAX_ITEMS = 20


def _clean(value):
    """title.rendered 里带 HTML 实体和零星标签, 清成纯文本"""
    text = re.sub(r"<[^>]+>", "", str(value or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def fetch(proxy=None):
    kwargs = {
        "headers": {"User-Agent": UA, "Accept": "application/json",
                    "Referer": "https://nationalpost.com/"},
        "timeout": 25,
        "impersonate": "chrome",
    }
    if proxy:
        kwargs["proxies"] = {"http": proxy, "https": proxy}
    res = requests.get(API, **kwargs)
    if res.status_code != 200:
        raise RuntimeError(f"HTTP {res.status_code} from {API}")
    data = res.json()
    if not isinstance(data, list):
        raise RuntimeError("wp-json posts 返回的不是数组")

    items, seen = [], set()
    for post in data:
        if not isinstance(post, dict):
            continue
        raw_title = post.get("title")
        if isinstance(raw_title, dict):
            raw_title = raw_title.get("rendered")
        title = _clean(raw_title)
        link = str(post.get("link") or "").strip()
        if not title or not link.startswith("http") or link in seen:
            continue
        seen.add(link)
        items.append({"title": title, "url": link, "hotScore": 0})
        if len(items) >= MAX_ITEMS:
            break
    if not items:
        raise RuntimeError("wp-json posts 里没有取到条目")
    return items
