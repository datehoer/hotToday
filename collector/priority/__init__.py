"""Public entry point for priority editorial sources and data series."""

import re

from . import articles, benchmarks, bls_data, economics
from .common import Run


def _site(name, category, country, kind, hours=6):
    return {"name": name, "category": category, "country": country, "language": "en",
            "type": kind, "interval_seconds": hours * 3600}


SOURCES = {
    "anthropic_engineering": _site("Anthropic Engineering", "ai", "US", "official_blog"),
    "deepseek_updates": _site("DeepSeek", "ai", "CN", "official_blog"),
    "qwen": _site("Qwen Research", "ai", "CN", "feed"),
    "metr": _site("METR", "ai", "US", "dataset", 24 * 7),
    "mlperf": _site("MLCommons MLPerf", "tech", "US", "dataset", 24),
    "tsmc_ir": _site("TSMC Investor Relations", "business", "TW", "dataset", 24),
    "sec_edgar": _site("SEC EDGAR", "business", "US", "dataset"),
    "bls": _site("U.S. Bureau of Labor Statistics", "business", "US", "feed"),
    "bls_data": _site("BLS Public Data API", "business", "US", "dataset", 24),
    "ars_ai": _site("Ars Technica AI", "ai", "US", "feed", 2),
}
for key in ("deepseek_updates","anthropic_engineering","qwen"):
    SOURCES[key]["interval_seconds"]=1800
SOURCES["sec_edgar"]["interval_seconds"]=3600
SOURCES["bls"]["channels"] = ["bls_cpi", "bls_empsit"]
SOURCES["qwen"]["channels"] = ["qwen_research", "qwen_archive"]
SOURCES["ars_ai"]["channels"] = ["ars_ai"]
if not economics.sec_agent():
    SOURCES["sec_edgar"].update(enabled=False, disabled_reason="HOTDAY_SEC_USER_AGENT required")


# These are single-item routes. Separate, exact index routes are only read internally.
_ROUTES = {
    "anthropic_engineering": r"www\.anthropic\.com/(?:research|engineering)/(?!team/?$)[a-z0-9][a-z0-9-]+/?",
    "deepseek_updates": r"api-docs\.deepseek\.com/(?:news/news(?:\d{6}|\d{4})|updates)/?",
    "qwen": (r"(?:qwen\.ai/blog\?id=[a-zA-Z0-9][a-zA-Z0-9_.-]{0,126}|"
             r"qwenlm\.github\.io/blog/[a-z0-9][a-z0-9_-]{0,126}/?)"),
    "metr": r"metr\.org/(?:time-horizons/?|assets/benchmark_results_\d+_\d+\.yaml)",
    "mlperf": benchmarks.ML_ROUTE,
    "tsmc_ir": r"(?:pr\.tsmc\.com/english/news/[0-9]+|investor\.tsmc\.com/english/monthly-revenue/20\d\d)/?",
    "sec_edgar": economics.SEC_ROUTE,
    "bls": r"www\.bls\.gov/news\.release/(?:archives/(?:cpi|empsit)_\d{8}|(?:cpi|empsit)\.nr0)\.htm",
    "ars_ai": r"arstechnica\.com/[a-z][a-z-]+/20\d\d/(?:0[1-9]|1[0-2])/[a-z0-9-]+/?",
}


def accepts(source: str, url: str) -> bool:
    if source == "bls_data":
        return isinstance(url, str) and url in bls_data.URLS
    if source == "bls" and isinstance(url, str) and url in economics.BLS_PDFS:
        return True
    return (isinstance(url, str) and source in _ROUTES
            and re.fullmatch("https://" + _ROUTES[source], url, re.ASCII) is not None)


_HANDLERS = {
    "bls_data": bls_data.collect,
    "anthropic_engineering": articles.news, "qwen": articles.news, "ars_ai": articles.news,
    "deepseek_updates": articles.deepseek, "metr": benchmarks.metr, "mlperf": benchmarks.mlperf,
    "tsmc_ir": economics.tsmc, "bls": economics.bls, "sec_edgar": economics.sec,
}


async def collect(source: str, *, limit: int = 25, url: str | None = None,
                  board: list[dict] | None = None, include_details: bool = True, recent=None
                  ) -> tuple[list[dict], dict]:
    """Read at most limit events, or exactly the requested public item when supplied."""
    run = Run(source, 1 if url else limit, include_details, lambda u: accepts(source, u))
    run.recent = recent if include_details and not url else None
    if source not in SOURCES or (url is not None and not run.allowed(url)):
        run.error("route", "route_rejected", url or "")
    elif limit > 0:
        await _HANDLERS[source](run, url)
        if not run.rows and not run.errors:
            run.error("parse", "empty_result", url or "")
    return run.rows, {**run.stats, "errors": run.errors}
