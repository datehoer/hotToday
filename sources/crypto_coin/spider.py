import json
import re

from curl_cffi import requests

# Crypto.com 价格页改版后不再内嵌 react-query 脱水数据 (window["__RQ_…"] 已经消失),
# 表格数据由页面前端调用 coin-info-api 的 screener 接口获取, 返回 {"ok": true, "coins": [...]},
# 每个币种带 name、slug、price_usd、percent_change_24h_native (已是百分数) 和 rank。
API_URL = (
    "https://crypto-coin-info-api.crypto.com/api/v2/users/coin_info/"
    "coin_screeners/most_traded?token_type=regular"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://crypto.com",
    "Referer": "https://crypto.com/us/price?asset_nav=crypto",
}

LIMIT = 100
NUM_RE = re.compile(r"^-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?$")


def _looks_like_coin(item):
    return isinstance(item, dict) and bool(item.get("slug")) and (
        "price_usd" in item or "price_native" in item or "rank" in item
    )


def _find_coins(payload):
    """从接口响应里取出币种数组。"""
    if isinstance(payload, dict):
        coins = payload.get("coins")
        if isinstance(coins, list) and (not coins or _looks_like_coin(coins[0])):
            return coins
        for value in payload.values():
            if isinstance(value, list) and value and _looks_like_coin(value[0]):
                return value
    if isinstance(payload, list) and payload and _looks_like_coin(payload[0]):
        return payload
    return []


def _to_float(value):
    """把接口里的数字 / 数字字符串转成 float, 不是数字就返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and NUM_RE.match(value.strip()):
        return float(value.strip())
    return None


def _format_price(value):
    price = _to_float(value)
    if price is None:
        return ""
    if price >= 1:
        return "${:,.2f}".format(price)
    if price >= 0.01:
        return "${:.4f}".format(price)
    if price >= 0.0001:
        return "${:.6f}".format(price)
    return "${:.8f}".format(price)


def _format_change(value):
    """percent_change_24h_native 已经是百分数 (6.66 表示 +6.66%)。"""
    change = _to_float(value)
    if change is None:
        return ""
    return "{:+.2f}%".format(change)


def _price_amount(coin):
    for key in ("price_usd", "price_native"):
        value = coin.get(key)
        amount = value.get("amount") if isinstance(value, dict) else value
        if amount not in (None, ""):
            return amount
    return None


def _rank_key(coin):
    rank = _to_float(coin.get("rank"))
    if rank is None:
        return (1, 0.0)
    return (0, rank)


def get_crypto_price():
    response = requests.get(API_URL, headers=HEADERS, timeout=30, impersonate="chrome")
    if response.status_code != 200:
        raise RuntimeError(
            "crypto.com coin screener returned HTTP {} for {}".format(
                response.status_code, API_URL
            )
        )

    payload = response.json()
    if not isinstance(payload, (dict, list)):
        raise RuntimeError("crypto.com coin screener returned unexpected JSON of " + API_URL)

    coins = _find_coins(payload)
    if not coins:
        raise RuntimeError("coin list not found in crypto.com coin screener response of " + API_URL)

    coins = [coin for coin in coins if isinstance(coin, dict) and coin.get("slug")]
    coins.sort(key=_rank_key)

    result = []
    seen = set()
    for coin in coins:
        slug = (coin.get("slug") or "").strip()
        name = (coin.get("name") or coin.get("symbol") or "").strip()
        if not name or not slug or slug in seen:
            continue
        seen.add(slug)
        price = _format_price(_price_amount(coin))
        change = coin.get("percent_change_24h_native")
        if change in (None, ""):
            change = coin.get("percent_change_24h")
        result.append({
            "url": "https://crypto.com/us/price/" + slug,
            "title": (name + " " + price).strip(),
            "hotScore": _format_change(change),
        })
        if len(result) >= LIMIT:
            break

    if len(result) < 50:
        raise RuntimeError(
            "crypto.com coin screener parsed only {} usable rows (need 50) from {}".format(
                len(result), API_URL
            )
        )
    return {"data": result}
