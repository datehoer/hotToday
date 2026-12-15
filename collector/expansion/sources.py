"""The list endpoints and the set of retrievable documents are disjoint."""

import os
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Site:
    name: str
    category: str
    country: str
    host: str
    route: str
    indexes: tuple[str, ...]
    body: str = ""
    kind: str = "official_blog"
    hours: int = 6
    language: str = "en"


# Indexes are exact constants. Paths may include a fixed query for publishers
# that identify a document by a numeric parameter instead of a path segment.
SITES = {
    "anthropic_research": Site(
        "Anthropic Research", "ai", "US", "www.anthropic.com",
        r"/research/(?!team/?$)[a-z0-9][a-z0-9-]+/?", ("/research",),
        'article [data-article-body], article div[class*="_body"]',
    ),
    "google_research": Site(
        "Google Research", "ai", "US", "research.google",
        r"/blog/[a-z0-9]+(?:-[a-z0-9]+)+/?", ("/blog/",),
        ".blog-detail-wrapper, article .rich-text",
    ),
    "mistral": Site(
        "Mistral AI", "ai", "FR", "mistral.ai",
        r"/news/(?!page/?$|archive/?$|rss/?$)[a-z0-9][a-z0-9-]+/?", ("/news/rss",),
        "article#blogpost, article .prose, main .prose, main .rich-text, main article",
    ),
    "meta_ai": Site(
        "Meta AI", "ai", "US", "ai.meta.com",
        r"/blog/[a-z0-9][a-z0-9-]+/?", ("/blog/",),
        '[itemprop="articleBody"], .blog-post-content, ._7h8s ._amgj, article, main [data-testid="blog-post"]',
    ),
    "artificial_analysis": Site(
        "Artificial Analysis", "ai", "US", "artificialanalysis.ai",
        r"/models/[a-z0-9][a-z0-9._-]{1,180}/?", ("/api/v2/data/llms/models",),
        kind="dataset", hours=24,
    ),
    "nvidia_news": Site(
        "NVIDIA Newsroom", "tech", "US", "nvidianews.nvidia.com",
        r"/news/[a-z0-9][a-z0-9-]+/?", ("/news?c=21926",), ".article-body",
    ),
    "tomshardware": Site(
        "Tom’s Hardware", "tech", "US", "www.tomshardware.com",
        r"/tech-industry/(?:manufacturing/)?semiconductors/[a-z0-9]+(?:-[a-z0-9]+)+/?",
        ("/feeds/tag/semiconductors",), "#article-body", "feed", 3,
    ),
    "bea": Site(
        "U.S. Bureau of Economic Analysis", "business", "US", "www.bea.gov",
        r"/news/20\d{2}/(?:gdp|gross-domestic-product|personal-income-and-outlays|"
        r"real-personal-consumption-expenditures)-[a-z0-9-]+/?",
        ("/news/current-releases",), ".release-body .field--name-body, .release-body",
    ),
    "hkexnews": Site(
        "HKEXnews", "business", "HK", "www.hkexnews.hk",
        r"/listedco/listconews/sehk/20\d{2}/(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])/"
        r"20\d{11,13}\.(?:pdf|htm)", ("/ncms/json/eds/lcisehk1relsde_1.json",),
        kind="dataset", hours=2,
    ),
    "meti": Site(
        "Ministry of Economy, Trade and Industry", "business", "JP", "www.meti.go.jp",
        r"/(?:english/press/20\d{2}/\d{4}[_-]\d{3}[a-z]?|"
        r"(?:english/)?press/(?P<year>20\d{2})/(?P<month>0[1-9]|1[0-2])/"
        r"(?:(?P=year)(?P=month)\d{2}(?:\d{3})?|(?P=month)\d{5}))\.html",
        ("/press/index.html", "/english/press/"), "#main .main, #mainContents, .main_contents, #main, main",
    ),
    "rbi": Site(
        "Reserve Bank of India", "business", "IN", "www.rbi.org.in",
        r"/Scripts/(?:AnnualReportPublications\.aspx\?[Ii][Dd]=\d{1,8}|"
        r"BS_PressReleaseDisplay\.aspx\?[Pp][Rr][Ii][Dd]=\d{1,8})",
        ("/Scripts/AnnualReportPublications.aspx", "/Scripts/BS_PressReleaseDisplay.aspx"),
        "#doublescroll table.brd-ptable1 tr.tablecontent1 > td, #divContent, #divDetails, #divPrint, #ctl00_ContentPlaceHolder1_divContent, "
        "table.tablebg, .page-content",
    ),
    "cna": Site(
        "CNA", "world", "SG", "www.channelnewsasia.com",
        r"/(?:asia|business)/[a-z0-9-]+-\d{5,10}/?",
        ("/api/v1/rss-outbound-feed?_format=xml&category=6511",
         "/api/v1/rss-outbound-feed?_format=xml&category=6936"), kind="feed",
    ),
    "mas": Site(
        "Monetary Authority of Singapore", "business", "SG", "www.mas.gov.sg",
        r"/news/(?:media-releases|speeches|parliamentary-replies|monographs-or-information-paper|"
        r"responses-to-media-queries|letters-to-editor|consultation-papers)/20\d{2}/[a-z0-9-]+/?",
        ("/",), "main ._mas-typeset.mas-rte-content, .mas-rich-text, .rich-text, .mas-content, .article-content, main article",
    ),
    "bcb": Site(
        "Banco Central do Brasil", "business", "BR", "www.bcb.gov.br",
        r"/controleinflacao/comunicadoscopom",
        ("/api/servico/sitebcb/copom/comunicados?quantidade=25",
         "/api/servico/sitebcb/historicotaxasjuros"),
        kind="dataset", hours=12, language="pt",
    ),
    "uk_cma": Site(
        "Competition and Markets Authority", "business", "GB", "www.gov.uk",
        r"/cma-cases/(?!email-signup/?$)[a-z0-9]+(?:-[a-z0-9]+)+/?",
        ("/cma-cases",), "#contents .gem-c-govspeak, .gem-c-govspeak",
    ),
    "uk_nao": Site(
        "National Audit Office", "business", "GB", "www.nao.org.uk",
        r"/reports/[a-z0-9][a-z0-9-]+/?", ("/reports/",), "article .entry.content, article .entry-content",
        hours=12,
    ),
    "esa": Site(
        "European Space Agency", "tech", "EU", "www.esa.int",
        r"/(?:Newsroom/Press_Releases/[A-Za-z0-9_][A-Za-z0-9_-]+|"
        r"media-advisories/(?:news-media/)?[a-z0-9][a-z0-9-]{1,240})/?",
        ("/api/search?category=media&contentType=media-advisory&initialItems=20&pageSize=20",),
        "main .articles-modules__text-only, .article__block, .article__body, .article-content, article",
    ),
    "science_news": Site(
        "Science News · AAAS", "tech", "US", "www.science.org",
        r"/content/article/[a-z0-9][a-z0-9-]+/?", ("/rss/news_current.xml",),
        ".article__body, .article-body, .bodySection, [property='articleBody']", "feed",
    ),
    "nature_news": Site(
        "Nature News", "tech", "GB", "www.nature.com",
        r"/articles/d41586-\d{3}-\d{5}-[0-9a-z]/?", ("/nature.rss",),
        '[data-test="article-body"], .c-article-body, .article-item__body', "feed",
    ),
    "nature_research": Site(
        "Nature · Open research", "tech", "GB", "www.nature.com",
        r"/articles/s41586-\d{3}-\d{5}-[0-9a-z]/?", ("/nature.rss",),
        ".c-article-body", "feed", hours=24,
    ),
}


def disabled_reason(source):
    if source == "cna" and os.getenv("HOTDAY_CNA_RSS_AUTHORIZED") != "1":
        return "HOTDAY_CNA_RSS_AUTHORIZED required for licensed RSS metadata"
    if source == "artificial_analysis":
        if os.getenv("HOTDAY_ARTIFICIAL_ANALYSIS_AUTHORIZED") != "1":
            return "HOTDAY_ARTIFICIAL_ANALYSIS_AUTHORIZED required"
        if not os.getenv("ARTIFICIAL_ANALYSIS_API_KEY", "").strip():
            return "ARTIFICIAL_ANALYSIS_API_KEY required"
    return ""


def metadata(key, site):
    data = {"name": site.name, "category": site.category, "language": site.language,
                "country": site.country, "type": site.kind, "interval_seconds": 3600 * site.hours}
    if site.kind=="feed":
        data["channels"]=[key]
    if reason := disabled_reason(key):
        data.update(enabled=False, disabled_reason=reason)
    return data


SOURCES = {key: metadata(key, site) for key, site in SITES.items()}


def accepts(source: str, url: str) -> bool:
    site = SITES.get(source)
    return bool(site and isinstance(url, str) and len(url) <= 1024 and re.fullmatch(
        "https://" + re.escape(site.host) + site.route, url, re.ASCII
    ))


def endpoints(source):
    site = SITES[source]
    return tuple("https://" + site.host + path for path in site.indexes)
