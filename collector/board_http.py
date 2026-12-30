"""Adapt the public GETs of registered board parsers to the shared reader.

The normal plugin module is always untouched. In managed mode only, the loader
creates a separate module and binds its HTTP dependency to PublicReader.
"""

import asyncio
import json
from urllib.parse import urlsplit

import requests
from requests.structures import CaseInsensitiveDict

from . import network, transport

# Reviewed, stateless public GETs. Do not infer destinations from request input.
GET_HOSTS = {
    "36kr": "www.36kr.com",
    "3dm": "www.3dmgame.com",
    "52pj": "www.52pojie.cn",
    "abc_au": "www.abc.net.au",
    "acfun": "www.acfun.cn",
    "anquanke": "www.anquanke.com",
    "asahi": "www.asahi.com",
    "baidu_hot_search": "top.baidu.com",
    "baijingchuhai": "www.baijing.cn",
    "bilibili_hot": "api.bilibili.com",
    "bizwatch": "news.bizwatch.co.kr",
    "bloomberg": "feeds.bloomberg.com",
    "cheapies": "www.cheapies.nz",
    "crypto_coin": "crypto-coin-info-api.crypto.com",
    "csdn": "blog.csdn.net",
    "dailymail": "www.dailymail.co.uk",
    "dcinside": "www.dcinside.com",
    "dezeen": "www.dezeen.com",
    "dianshangbao": "www.dsb.cn",
    "diyicaijing": "www.yicai.com",
    "dongchedi": "www.dongchedi.com",
    "douban_movie": "movie.douban.com",
    "fivech": "itest.5ch.io",
    "foxnews": "www.foxnews.com",
    "freebuf": "www.freebuf.com",
    "github": "github.com",
    "google_search": "trends.google.com",
    "googlenews": "news.google.com",
    "hacknews": "news.ycombinator.com",
    "heise": "www.heise.de",
    "historytoday": "hao.360.com",
    "hupu": "bbs.hupu.com",
    "ifanr": "www.ifanr.com",
    "ithome": "m.ithome.com",
    "jin10": "flash-api.jin10.com",
    "kanxue": "bbs.kanxue.com",
    "lemonde": "www.lemonde.fr",
    "linuxdo": "linux.do",
    "mcpmarket": "mcpmarket.cn",
    "mumsnet": "www.mumsnet.com",
    "mydealz": "www.mydealz.de",
    "nate_pann": "pann.nate.com",
    "nationalpost": "nationalpost.com",
    "naver_news": "news.naver.com",
    "needknow": "www.ithome.com",
    "newsau": "www.news.com.au",
    "newsis": "www.newsis.com",
    "nhk": "www3.nhk.or.jp",
    "nodeseek": "www.nodeseek.com",
    "nytimes": "rss.nytimes.com",
    "ozbargain": "www.ozbargain.com.au",
    "pengpai": "cache.thepaper.cn",
    "qichezhijia": "club.autohome.com.cn",
    "readhub": "readhub.cn",
    "rt": "www.rt.com",
    "sbs_au": "www.sbs.com.au",
    "secrss": "www.secrss.com",
    "shuimu": "www.newsmth.net",
    "sina": "sinanews.sina.cn",
    "sina_news": "top.finance.sina.com.cn",
    "sina_sport": "sports.sina.com.cn",
    "steam": "store.steampowered.com",
    "stuff": "www.stuff.co.nz",
    "sueddeutsche": "rss.sueddeutsche.de",
    "taipingyang": "www.pcauto.com.cn",
    "taptap": "www.taptap.cn",
    "tencent_news": "r.inews.qq.com",
    "thehackernews": "feeds.feedburner.com",
    "tvnz": "www.1news.co.nz",
    "v2ex": "www.v2ex.com",
    "wallstreetcn": "api-one-wscn.awtmt.com",
    "weibo_hot_search": "weibo.com",
    "woshipm": "www.woshipm.com",
    "yna": "en.yna.co.kr",
    "youxiputao": "www.youxituoluo.com",
    "zeit": "newsfeed.zeit.de",
    "zhanku": "www.zcool.com.cn",
}
HOME_HOSTS = {
    "coolan": "api.coolapk.com",
    "douyin_hot": "www.douyin.com",
    "dzenru": "dzen.ru",
    "ft": "www.ft.com",
    "geekzone": "gadget.geekzone.co.nz",
    "hostloc": "hostloc.com",
    "huxiu": "www.huxiu.com",
    "kuandaishan": "club.kdslife.com",
    "openeye": "api.eyepetizer.net",
    "pmcaff": "coffee.pmcaff.com",
    "qidian": "www.qidian.com",
    "wsj": "www.wsj.com",
    "xueqiu": "xueqiu.com",
    "yiche": "mapi.yiche.com",
    "youshedubao": "www.uisdc.com",
    "zongheng": "www.zongheng.com",
}


def supported(spec):
    return spec["fetch"]["type"] in ("json", "rss") or spec["key"] in GET_HOSTS


class PublicReader:
    managed = True

    def __init__(self, host):
        self.host = host

    def get(
        self, url, *, params=None, headers=None, timeout=12, impersonate=None, proxies=None, verify=True
    ):
        # The policy supplies the route and TLS is always verified. Only public
        # request headers are eligible, even if a plugin changes in the future.
        headers = {
            k: v
            for k, v in (headers or {}).items()
            if k.lower()
            in {
                "user-agent",
                "accept",
                "accept-language",
                "referer",
                "origin",
                "x-requested-with",
                "cache-control",
            }
        }
        url = requests.Request("GET", url, params=params).prepare().url

        def allowed(value):
            return urlsplit(value).hostname == self.host

        result = asyncio.run(
            transport.fetch(
                url,
                allowed=allowed,
                max_bytes=4 * 1024 * 1024,
                timeout=timeout,
                headers=headers,
                types=transport.DEFAULT_TYPES
                | {"application/javascript", "text/javascript", "application/rdf+xml"},
            )
        )
        response = requests.Response()
        response.url = result.url
        response.status_code = result.status
        response.headers = CaseInsensitiveDict(result.headers)
        response.encoding = requests.utils.get_encoding_from_headers(response.headers)
        if not response.encoding or response.encoding.lower() == "iso-8859-1":
            response.encoding = "utf-8"
        response._content = result.body
        response._content_consumed = True
        return response


def bind(module, key):
    reader = PublicReader(GET_HOSTS[key])
    names = ("curl_requests", "plain_requests") if key == "baidu_hot_search" else ("requests",)
    for name in names:
        if not hasattr(module, name):
            raise ValueError("unrecognized board HTTP client")
        setattr(module, name, reader)


def fetch(spec, plugins):
    policy = network.effective()
    timeout = policy.timeout_seconds or spec["timeout_s"]
    retries = spec["retries"] if policy.retries is None else policy.retries
    if policy.client == "default" and policy.route == "default":
        return plugins.fetch(dict(spec, timeout_s=timeout, retries=retries))
    if not supported(spec):
        raise ValueError("unsupported board transport")
    kind = spec["fetch"]["type"]
    client = (
        policy.client if policy.client != "default" else ("curl_cffi" if kind == "json" else "aiohttp")
    )
    route = (
        policy.route
        if policy.route != "default"
        else ("subpool" if spec["proxy"] == "subpool" else "direct")
    )
    # One retry loop per request. Avoid re-running the whole plug-in on HTTP failures.
    with network.board_policy(network.Policy(client, route, timeout, retries)):
        f = spec["fetch"]
        if kind == "python":
            if plugins.missing(spec):
                raise RuntimeError("missing_plugin_dependency")
            func = plugins._entry(plugins.SOURCES_DIR / spec["key"], f["entry"], "none", managed=True)
            return plugins._call(func, (timeout + 2) * (retries + 1) + retries * 2)
        url = plugins._render(f["url"], f.get("vars", {}))
        headers = {k: plugins._render(str(v), f["vars"]) for k, v in f.get("headers", {}).items()}
        response = PublicReader(urlsplit(url).hostname).get(url, headers=headers)
        if kind == "rss":
            return plugins.parse_rss(url, response.content)
        return json.loads(response.content)
