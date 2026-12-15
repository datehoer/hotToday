"""Public BLS observations. Statistical periods are not publication dates."""

import json
import os
import re
from datetime import UTC, datetime

from collector import network
from collector.transport import BLS_API, FetchError

SERIES = {
    "CUUR0000SA0": ("CPI-U, all items, U.S. city average", "index (1982-84=100)", False),
    "LNS14000000": ("Unemployment rate", "percent", True),
    "CES0000000001": ("Total nonfarm payroll employment", "thousands of jobs", True),
}
URLS = {BLS_API + key: key for key in SERIES}


class APIError(ValueError):
    """A declared API failure may arrive in an HTTP 200 response."""


def _key():
    return os.getenv("HOTDAY_BLS_API_KEY", "").strip()


def registered_payload(ids):
    if not ids or len(set(ids)) != len(ids) or any(i not in SERIES for i in ids):
        raise FetchError("route_rejected", BLS_API)
    key = _key()
    if not re.fullmatch(r"[a-zA-Z0-9]{32}", key):
        raise FetchError("invalid_bls_key", BLS_API)
    year = datetime.now(UTC).year
    return {"seriesid": list(ids), "startyear": str(year - 2), "endyear": str(year),
            "catalog": True, "registrationkey": key}


def _series(body, requested):
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError("Invalid BLS envelope")
    # Error messages can echo the submitted key. Persist only fixed reason codes.
    message = str(payload.get("message", ""))
    if re.search(r"threshold|limit|quota|too many", message, re.I):
        raise APIError("api_limit")
    if re.search(r"registration[ _-]?key|api[ _-]?key|not registered", message, re.I):
        raise APIError("api_registration")
    if payload.get("status") != "REQUEST_SUCCEEDED":
        raise APIError("api_rejected")
    results = payload.get("Results")
    series = results.get("series") if isinstance(results, dict) else None
    if not isinstance(series, list):
        raise ValueError("Invalid BLS response")
    by_id = {}
    for entry in series:
        series_id = entry.get("seriesID") if isinstance(entry, dict) else None
        if series_id not in requested or series_id in by_id:
            raise ValueError("Unexpected BLS series")
        by_id[series_id] = entry
    return by_id


def observations(data):
    if not isinstance(data, list):
        raise ValueError("Missing BLS data")
    key = _key()
    if key and key in str(data):
        raise APIError("api_rejected")
    values = {}
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("Invalid BLS observation")
        month = item.get("period")
        if month == "M13":  # annual average
            continue
        year, value = item.get("year"), item.get("value")
        if (not re.fullmatch(r"[0-9]{4}", year or "") or not re.fullmatch(r"M(0[1-9]|1[0-2])", month or "")
                or not isinstance(value, str) or len(value) > 32):
            raise ValueError("Invalid BLS month or value")
        period = f"{year}-{month[1:]}"
        if period in values:
            raise ValueError("Duplicate BLS month")
        notes = [n for n in item.get("footnotes", []) if isinstance(n, dict) and n.get("text")]
        if value == "-" and notes:
            # BLS publishes a documented gap for some months. Never impute zero.
            value = None
        elif not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
            raise ValueError("Invalid BLS value")
        values[period] = {"period": period, "value": value, "footnotes": notes}
    if not values:
        raise ValueError("No monthly observations")
    return [values[period] for period in sorted(values, reverse=True)]


def _add(run, target, rows):
    key = URLS[target]
    title, unit, adjusted = SERIES[key]
    latest = rows[0]
    period = latest["period"]
    fields = dict(series_id=key, event_key=period, period=period, unit=unit,
                  seasonally_adjusted=adjusted, credit="U.S. Bureau of Labor Statistics")
    if not run.details:
        run.add(target, title, kind="lead", **fields)
        return
    adjustment = "seasonally adjusted" if adjusted else "not seasonally adjusted"
    notes = " ".join(str(n["text"]) for n in latest["footnotes"])
    display = f"{latest['value']} {unit}" if latest["value"] is not None else "unavailable"
    summary = f"{title} ({key}), {period}: {display}, {adjustment}. {notes}".strip()
    table = {"caption": title, "unit": unit, "seasonally_adjusted": adjusted,
             "series_id": key, "url": target, "rows": rows}
    run.add(target, f"{title} · {period}", summary, kind="dataset", tables=[table], **fields)


async def collect(run, url):
    targets = [url] if url else list(URLS)[:run.limit]
    activity = network.current()
    probe = activity and activity.probe
    if probe:
        targets = targets[:1]
    registered = not probe and bool(_key())
    batches = [targets] if registered else [[target] for target in targets]
    for batch in batches:
        ids = tuple(URLS[target] for target in batch)
        endpoint = BLS_API if registered else batch[0]
        options = {"bls_series": ids} if registered else {}
        run.stats["attempted"] += len(batch)
        page = await run.fetch(endpoint, "dataset", allowed=lambda u, expected=endpoint: u == expected,
                               headers={"Accept": "application/json"}, types={"application/json"},
                               max_bytes=262144, retries=0, **options)
        if not page:
            if run.reader.stopped or run.errors[-1]["status"] in (403, 405, 429):
                break
            continue
        try:
            series = _series(page.body, ids)
        except APIError as exc:
            run.error("dataset", str(exc), endpoint, page.status)
            if str(exc) in ("api_limit", "api_registration"):
                break
            continue
        except (ValueError, TypeError, RecursionError):
            run.error("dataset", "invalid_series", endpoint, page.status)
            continue
        for target in batch:
            entry = series.get(URLS[target])
            if entry is None:
                run.error("dataset", "missing_series", target, page.status)
                continue
            try:
                rows = observations(entry.get("data"))
            except APIError as exc:
                run.error("dataset", str(exc), target, page.status)
                continue
            except (ValueError, TypeError, RecursionError):
                run.error("dataset", "invalid_series", target, page.status)
                continue
            if registered and isinstance(entry.get("catalog"), dict) and entry["catalog"]:
                run.stats["catalog_series"] += 1
            _add(run, target, rows)
