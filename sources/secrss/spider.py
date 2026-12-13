from curl_cffi import requests
import pyquery
from urllib.parse import urljoin


def get_secrss_data():
    # 安全内参（奇安信旗下安全媒体）首页文章列表
    url = "https://www.secrss.com/"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    res = requests.get(url, headers=headers, timeout=30, impersonate="chrome")
    if res.status_code != 200:
        raise RuntimeError("secrss 首页返回状态码 %s" % res.status_code)
    doc = pyquery.PyQuery(res.content.decode("utf-8", errors="replace"))

    # 首页文章列表：<h2 class="title"><a href="https://www.secrss.com/articles/...">标题</a></h2>
    anchors = list(doc("h2.title a").items())
    if not anchors:
        anchors = list(doc(".title a").items())

    data = []
    seen = set()
    for a in anchors:
        title = a.text().strip() or (a.attr("title") or "").strip()
        href = a.attr("href")
        if not title or not href:
            continue
        link = urljoin(url, href)
        if link in seen:
            continue
        seen.add(link)
        data.append({
            "title": title,
            "url": link,
            "hotScore": 0,
        })

    if not data:
        raise RuntimeError("secrss 首页未解析到任何文章条目")
    return {"data": data}
