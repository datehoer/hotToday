"""Publisher-specific article routes and fixed discovery URLs.

Discovery endpoints are not article routes. A response can never expand either list.
"""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class PressSource:
    name: str
    host: str
    path: str
    body: str
    index: str
    rss: bool = False
    parts: str = ":scope > p"


PRESS = {
    "openai": PressSource(
        "OpenAI", "openai.com", r"/index/[a-z0-9-]+/?", "main article .col-span-full",
        "/news/rss.xml", True, ":scope > p, :scope > ul > li",
    ),
    "anthropic": PressSource(
        "Anthropic", "www.anthropic.com", r"/(?!(?:news/safeguards)/?$)(?:(?:news|research)/(?!(?:announcements|features|security|partnerships|product|policy)/?$)[a-z0-9-]+|claude-[a-z0-9-]+)/?",
        'article div[class*="_body"]', "/news",
    ),
    "deepmind": PressSource(
        "Google DeepMind", "deepmind.google", r"/blog/[a-z0-9-]+/?",
        "main#page-content .rich-text", "/blog/rss.xml", True,
    ),
    "huggingface": PressSource(
        "Hugging Face", "huggingface.co", r"/blog/(?:[A-Za-z0-9_-]+/)?[A-Za-z0-9_-]+/?",
        "main .blog-content > div", "/blog/feed.xml", True,
    ),
    "arxiv": PressSource(
        "arXiv · 预印本摘要", "arxiv.org", r"/abs/[0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?",
        "blockquote.abstract", "/list/cs.AI/recent",
    ),
    "techcrunch": PressSource(
        "TechCrunch", "techcrunch.com", r"/20[0-9]{2}/[01][0-9]/[0-3][0-9]/[a-z0-9-]+/?",
        "main .entry-content.wp-block-post-content", "/feed/", True,
    ),
    "ieeespectrum": PressSource(
        "IEEE Spectrum", "spectrum.ieee.org", r"/[a-z0-9]+(?:-[a-z0-9]+)+/?",
        "article .body-description", "/feeds/feed.rss", True,
    ),
    "worldbank": PressSource(
        "世界银行数据博客", "blogs.worldbank.org", r"/en/opendata/[a-z0-9-]+/?",
        "main .cmp-text", "/en/opendata", parts="p",
    ),
    "federalreserve": PressSource(
        "美联储", "www.federalreserve.gov", r"/newsevents/pressreleases/[a-z]+[0-9]{8}[a-z]\.htm",
        "#article > .col-sm-8", "/feeds/press_all.xml", True,
    ),
    "eurostat": PressSource(
        "欧盟统计局", "ec.europa.eu", r"/eurostat/web/products-eurostat-news/w/ddn-[0-9]{8}-[0-9]+",
        ".publication-web-content", "/eurostat/web/main/news", parts="p.ecl-u-type-paragraph",
    ),
    "destatis": PressSource(
        "德国联邦统计局", "www.destatis.de", r"/EN/Press/20[0-9]{2}/[01][0-9]/PE[A-Za-z0-9_]+\.html",
        "main #content.richtext", "/EN/Home/_node.html",
    ),
    "stats_cn": PressSource(
        "中国国家统计局", "www.stats.gov.cn", r"/sj/zxfb/20[0-9]{4}/t20[0-9]{6}_[0-9]+\.html",
        ".txt-content .trs_editor_view > div", "/sj/zxfb/",
    ),
    "ons": PressSource(
        "英国国家统计局", "www.ons.gov.uk", r"/economy/(?:[a-z0-9]+/){1,4}bulletins/[a-z0-9]+/[a-z0-9]+/?",
        "article .section__content--markdown > section", "/releasecalendar?view=published",
        parts=":scope > p, :scope > ul > li",
    ),
    "abs_au": PressSource(
        "澳大利亚统计局", "www.abs.gov.au", r"/statistics/(?:labour|people|economy|industry)/[a-z0-9-]+/[a-z0-9-]+/(?!latest-release/?$)[a-z0-9-]+/?",
        "main .abs-section-content .abs-content, main .field-key-statistics .text-formatted", "/",
        parts=":scope > p, :scope > ul > li",
    ),
}


@dataclass(frozen=True)
class Publisher:
    name: str
    hosts: tuple[str, ...]
    route: str
    paragraphs: str
    indexes: dict[str, str]


_WP = (
    ".entry-content > p, .wp-block-post-content > p, .post-content > p, "
    ".article-content > p, .article-body > p, .single-post-content > p, "
    ".single-article-content > p, .article__body > p, [itemprop=articleBody] > p"
)
_DAY = r"/20[0-9]{2}/[01]?[0-9]/[0-3]?[0-9]/[a-z0-9-]+/?"
_BBC = {
    "africa": "world/africa", "latin_america": "world/latin_america",
    "middle_east": "world/middle_east", "india": "world/asia/india", "asia": "world/asia",
    "europe": "world/europe", "business": "business", "technology": "technology",
    "science": "science_and_environment",
}
_GUARDIAN = {
    "africa": "world/africa", "americas": "world/americas",
    "south_asia": "world/south-and-central-asia", "middle_east": "world/middleeast",
    "europe": "world/europe-news", "development": "global-development",
    "business": "us/business", "technology": "us/technology",
}
PUBLISHERS = {
    "bbc": Publisher(
        "BBC News", ("www.bbc.com", "www.bbc.co.uk"),
        r"/news/articles/[a-z0-9]{10,16}/?",
        'article [data-component="text-block"] p, main [data-component="text-block"] p, '
        'main [class*="-RichTextContainer"] > p, article [class*="-RichTextContainer"] > p',
        {key: f"https://feeds.bbci.co.uk/news/{section}/rss.xml" for key, section in _BBC.items()},
    ),
    "guardian": Publisher(
        "The Guardian", ("www.theguardian.com",),
        r"/(?:world|business|technology|global-development|science|environment|media|society|"
        r"politics|us-news|australia-news|uk-news)/20[0-9]{2}/[a-z]{3}/[0-3][0-9]/[a-z0-9-]+/?",
        '.article-body-commercial-selector > p, [data-gu-name="body"] > p, '
        'article [itemprop="articleBody"] > p, .article-body-commercial-selector > section[data-hotday-qa] '
        '> div[data-spacefinder-role="nested"] > :is(h2, p)',
        {key: f"https://www.theguardian.com/{section}/rss" for key, section in _GUARDIAN.items()},
    ),
    "aljazeera": Publisher(
        "Al Jazeera", ("www.aljazeera.com",),
        r"/(?:news|economy|features|environment|climate-crisis|science-and-technology)" + _DAY,
        ".wysiwyg--all-content > p, article .wysiwyg > p",
        {"news": "https://www.aljazeera.com/xml/rss/all.xml"},
    ),
    "unnews": Publisher(
        "UN News", ("news.un.org",), r"/en/story/20[0-9]{2}/[01][0-9]/[0-9]{6,9}/?",
        "article .field--name-body p, article .field--name-field-text-column p, "
        "article .field--name-field-text p, article .field--name-field-paragraphs p, "
        "main .field--name-field-text-column p, main .field--name-body p",
        {"world": "https://news.un.org/feed/subscribe/en/news/all/rss.xml"},
    ),
    "indianexpress": Publisher(
        "The Indian Express", ("indianexpress.com",),
        r"/article/(?:business|technology)/(?:[a-z0-9-]+/){0,2}[a-z0-9-]+-[0-9]{6,9}/?",
        '#pcl-full-content > p, .story_details > p, .full-details > p, '
        '#pcl-full-content .translation-content-en [id^="translation-content-body-"] > p',
        {key: f"https://indianexpress.com/section/{key}/feed/" for key in ("business", "technology")},
    ),
    "dawn": Publisher(
        "Dawn", ("www.dawn.com",), r"/news/[0-9]{6,9}(?:/[a-z0-9-]+)?/?",
        ".story__content > p, .story__content [itemprop=articleBody] > p",
        {"business": "https://www.dawn.com/feeds/business"},
    ),
    "techcabal": Publisher(
        "TechCabal", ("techcabal.com",), _DAY, _WP,
        {"technology": "https://techcabal.com/feed/"},
    ),
    "disruptafrica": Publisher(
        "Disrupt Africa", ("disruptafrica.com",), _DAY, _WP,
        {"technology": "https://disruptafrica.com/feed/"},
    ),
    "restofworld": Publisher(
        "Rest of World", ("restofworld.org",), r"/20[0-9]{2}/[a-z0-9-]+/?", _WP,
        {"technology": "https://restofworld.org/feed/latest/"},
    ),
    "techeu": Publisher(
        "Tech.eu", ("tech.eu",), _DAY,
        _WP + ", .article-content > blockquote, .post-content > blockquote, .entry-content > blockquote",
        {"technology": "https://tech.eu/feed/"},
    ),
    "tecnoblog": Publisher(
        "Tecnoblog", ("tecnoblog.net",), r"/(?:noticias|especiais)/[a-z0-9-]+/?",
        "article.article-content > .entry > p",
        {"technology": "https://tecnoblog.net/feed/"},
    ),
    "agenciabrasil": Publisher(
        "Agência Brasil", ("agenciabrasil.ebc.com.br",),
        r"/[a-z-]+/noticia/20[0-9]{2}-[01][0-9]/[a-z0-9-]+/?",
        ".field--name-body p, .field-name-body p, .conteudo-noticia p, .materia__conteudo p",
        {"news": "https://agenciabrasil.ebc.com.br/rss/ultimasnoticias/feed.xml"},
    ),
    "mercopress": Publisher(
        "MercoPress", ("en.mercopress.com",), _DAY,
        "section.content-page > .cnt > p",
        {"americas": "https://en.mercopress.com/rss/"},
    ),
}


@dataclass(frozen=True)
class ArticleSite:
    host: str
    path: str
    body: str


BOARD = {
    "yna": ArticleSite("en.yna.co.kr", r"/view/AEN[0-9]+", "article.story-news"),
    "heise": ArticleSite(
        "www.heise.de", r"/news/[a-zA-Z0-9._~-]+-[0-9]+\.html", "article#meldung .article-content"
    ),
    "bizwatch": ArticleSite(
        "news.bizwatch.co.kr",
        r"/article/[a-z0-9_-]+/[0-9]{4}/[0-9]{2}/[0-9]{2}/[0-9]+",
        "article .news_body",
    ),
    "globalnews": ArticleSite(
        "globalnews.ca", r"/news/[0-9]+/[a-z0-9-]+/?", "article.l-article__text"
    ),
    "ifanr": ArticleSite("www.ifanr.com", r"/[0-9]+/?", "article.c-article-content"),
    "diyicaijing": ArticleSite(
        "www.yicai.com", r"/news/[0-9]+\.html", "#multi-text"
    ),
}

_BOARD_NAMES = {
    "yna": "韩联社", "heise": "heise", "bizwatch": "Bizwatch", "globalnews": "Global News",
    "ifanr": "爱范儿", "diyicaijing": "第一财经",
}

# The country identifies the publisher, not the subject of individual stories.
_GROUPS = {
    ("ai", "en", "US"): ("openai", "anthropic", "huggingface", "arxiv"),
    ("ai", "en", "GB"): ("deepmind",),
    ("tech", "en", "US"): ("techcrunch", "ieeespectrum", "restofworld"),
    ("tech", "en", "NG"): ("techcabal",),
    ("tech", "en", "ZA"): ("disruptafrica",),
    ("tech", "en", "EU"): ("techeu",),
    ("tech", "de", "DE"): ("heise",),
    ("tech", "zh", "CN"): ("ifanr",),
    ("tech", "pt", "BR"): ("tecnoblog",),
    ("business", "en", "US"): ("federalreserve",),
    ("business", "en", "EU"): ("eurostat",),
    ("business", "en", "DE"): ("destatis",),
    ("business", "en", "GB"): ("ons",),
    ("business", "en", "AU"): ("abs_au",),
    ("business", "en", "INT"): ("worldbank",),
    ("business", "en", "PK"): ("dawn",),
    ("business", "ko", "KR"): ("bizwatch",),
    ("business", "zh", "CN"): ("stats_cn", "diyicaijing"),
    ("world", "en", "GB"): ("bbc", "guardian"),
    ("world", "en", "QA"): ("aljazeera",),
    ("world", "en", "IN"): ("indianexpress",),
    ("world", "en", "UY"): ("mercopress",),
    ("world", "en", "INT"): ("unnews",),
    ("world", "en", "CA"): ("globalnews",),
    ("world", "en", "KR"): ("yna",),
    ("world", "pt", "BR"): ("agenciabrasil",),
}


def _metadata(key, group):
    category, language, country = group
    if key in PUBLISHERS:
        site = PUBLISHERS[key]
        item = {"name": site.name, "type": "feed", "channels": [f"{key}_{k}" for k in site.indexes]}
    elif key in PRESS:
        item = {"name": PRESS[key].name, "type": "official_blog"}
    else:
        item = {"name": _BOARD_NAMES[key], "type": "board_detail"}
    seconds = 1800 if key in PUBLISHERS or category == "ai" else 3600
    return dict(item, category=category, language=language, country=country, interval_seconds=seconds)


SOURCES = {key: _metadata(key, group) for group, keys in _GROUPS.items() for key in keys}

_GOOGLE_BLOG = (
    r"/innovation-and-ai/(?:models-and-research/(?:google-deepmind|gemini-models|google-research)"
    r"|technology/developers-tools)"
    r"/[a-z0-9-]+/?"
)


def target(source: str, url: str) -> str | None:
    """Only these article paths identify stories. Drop query and fragment before fetching."""
    if not isinstance(url, str) or len(url) > 4096 or re.search(r"[\x00-\x20\x7f\\]", url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    if source == "deepmind" and parsed.netloc == "blog.google":
        route = _GOOGLE_BLOG
    elif source in PUBLISHERS and parsed.netloc in PUBLISHERS[source].hosts:
        route = PUBLISHERS[source].route
    elif (site := PRESS.get(source) or BOARD.get(source)) and parsed.netloc == site.host:
        route = site.path
    else:
        return None
    if re.fullmatch(route, parsed.path):
        return f"https://{parsed.netloc}{parsed.path}"
    return None


def accepts(source: str, url: str) -> bool:
    return target(source, url) is not None
