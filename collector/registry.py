"""The same registry describes board-only, dual-use and private content sources."""

import re
from functools import lru_cache
from urllib.parse import urlsplit

from .transport import FetchError, checked_url


@lru_cache
def providers():
    from . import expansion, press, priority

    result = {}
    for module in (press, priority, expansion):
        for key in module.SOURCES:
            if key in result or not re.fullmatch("[a-z0-9_]+", key):
                raise ValueError(f"Invalid or duplicate source: {key}")
            result[key] = module
    return result


@lru_cache
def catalog():
    import plugins

    boards, bad = plugins.load_sources(import_entries=False)
    result = {}
    for b in boards:
        key = b["key"]
        result[key] = {
            "source": key,
            "name": b["name"],
            "category": "board",
            "type": "board",
            "language": "",
            "country": "",
            "enabled": b["enabled"],
            "public_board": True,
            "disabled_reason": b.get("disabled_reason"),
            "interval_seconds": 3600,
            "capabilities": ["list", "history", "refresh"],
            "consumers": ["board", "search"],
        }
    for key in bad:
        result[key] = {
            "source": key,
            "name": key,
            "category": "board",
            "type": "board",
            "language": "",
            "country": "",
            "enabled": False,
            "public_board": True,
            "disabled_reason": "invalid_plugin",
            "interval_seconds": 3600,
            "capabilities": [],
            "consumers": [],
        }
    for key, module in providers().items():
        spec = module.SOURCES[key]
        board = result.get(key)
        result[key] = {
            **(board or {}),
            **spec,
            "source": key,
            "enabled": bool(spec.get("enabled", True) and (board is None or board["enabled"])),
            "public_board": board is not None,
            "capabilities": ["list", "article", "history", "refresh", "versions"]
            + (["dataset"] if spec.get("type") == "dataset" else []),
            "consumers": (["board"] if board else []) + ["press", "search", "agent"],
        }
    return result


def permitted(source, url):
    site = providers().get(source)
    if not site or not isinstance(url, str):
        return False
    try:
        # Bound client-supplied queries. Never allow credentials or arbitrary fetch targets.
        if re.search(
            r"(?i)(?:^|[&;])(?:key|token|secret|access_token|signature|api_key|password)=",
            urlsplit(url).query,
        ):
            return False
        checked_url(url, lambda u: site.accepts(source, u))
    except (FetchError, ValueError, TypeError):
        return False
    return True


def select(sources=None, group=None, *, enabled=True):
    specs = catalog()
    if (sources is None) == (group is None):
        raise ValueError("Specify sources or source_group")
    if group:
        if group not in ("press_global", "boards", "feeds", "board_details"):
            raise ValueError("Unknown source group")
        sources = [
            k
            for k, s in specs.items()
            if s["enabled"]
            and {
                "press_global": "press" in s["consumers"],
                "boards": s["public_board"],
                "feeds": bool(s.get("channels")),
                "board_details": s["public_board"] and k in providers(),
            }[group]
        ]
    if not sources:
        raise ValueError("No sources selected")
    for key in sources:
        if key not in specs or (enabled and not specs[key]["enabled"]):
            raise ValueError(f"Unknown or disabled source: {key}")
    return list(dict.fromkeys(sources))
