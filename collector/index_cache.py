"""Small per-worker validator cache for public indexes. Always revalidate over HTTPS."""

import re
import threading
from collections import OrderedDict
from dataclasses import replace

_entries = OrderedDict()
_lock = threading.Lock()
_SAFE = {"etag", "last-modified", "content-type", "cache-control", "vary"}


def lookup(key):
    with _lock:
        page = _entries.get(key)
    if not page:
        return None, {}
    return page, {header: page.headers[field] for field, header in
                  (("etag", "If-None-Match"), ("last-modified", "If-Modified-Since"))
                  if field in page.headers}


def update(key, page):
    headers = page.headers
    vary = {v.strip().lower() for v in headers.get("vary", "").split(",")}
    cacheable = (
        0 < len(page.body) <= 1024 * 1024
        and not re.search(r"no-store|private", headers.get("cache-control", ""), re.I)
        and "set-cookie" not in headers
        and vary <= {"", "accept-encoding", "accept", "user-agent", "accept-language"}
        and (headers.get("etag") or headers.get("last-modified"))
        and all(re.fullmatch(r"[\x20-\x7e]{1,512}", headers[k]) for k in ("etag", "last-modified")
                if k in headers)
    )
    with _lock:
        _entries.pop(key, None)
        if cacheable:
            _entries[key] = replace(page, headers={k: v for k, v in headers.items() if k in _SAFE})
            if len(_entries) > 16:
                _entries.popitem(last=False)
