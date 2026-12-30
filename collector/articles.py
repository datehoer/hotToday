"""Normalize source evidence, keep changed versions and associate exact runs."""

import json
from datetime import UTC, date, datetime
from hashlib import sha256
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from psycopg2.extras import Json

from . import registry


def canonical(url):
    parts = urlsplit(url)
    if not parts.hostname or parts.scheme not in ("https", "http") or parts.username is not None:
        raise ValueError("Invalid article address")
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in {"gclid", "fbclid"}
    ]
    return urlunsplit(
        (parts.scheme, parts.netloc.lower(), parts.path.rstrip("/") or "/", urlencode(query), "")
    )


def confirmed_brasil_time(row):
    """Use RSS precision only when the byline and original feed item agree."""
    if row.get("source") != "agenciabrasil" or row.get("feed_channel") != "agenciabrasil_news":
        return None
    from .press.sources import target

    original = row.get("source_record")
    article = target("agenciabrasil", row.get("hot_url"))
    if (not article or not isinstance(original, dict)
            or original.get("feed_channel") != row["feed_channel"]
            or target("agenciabrasil", original.get("hot_url")) != article):
        return None
    try:
        visible = datetime.fromisoformat(row["visible_published_at"])
        feed = datetime.fromisoformat(row["feed_published_at"])
        indexed = datetime.fromisoformat(original["feed_published_at"])
        if (visible.utcoffset() is not None and feed.utcoffset() is not None
                and indexed == feed and feed <= datetime.now(UTC)
                and visible == feed.replace(second=0, microsecond=0)):
            return feed.astimezone(visible.tzinfo)
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def publication(row):
    # Keep all three pieces of evidence in the payload. Only the timestamp
    # used for snapshot selection and freshness changes.
    if confirmed := confirmed_brasil_time(row):
        return confirmed, None
    for key in ("article_published_at", "feed_published_at"):
        if not row.get(key):
            continue
        try:
            stamp = datetime.fromisoformat(row[key])
            if stamp.utcoffset() is not None:
                return stamp, None
        except (TypeError, ValueError, OverflowError):
            pass
        row.pop(key, None)
    try:
        return None, date.fromisoformat(row.get("article_date", ""))
    except (TypeError, ValueError):
        row.pop("article_date", None)
        return None, None


def store(cur, source, row):
    row = dict(row, source=source)
    url = row["hot_url"]
    address = canonical(url)
    spec = registry.catalog()[source]
    # Freeze attribution with the article. A later source rename cannot rewrite a past edition.
    row.setdefault("publisher", spec["name"])
    row.setdefault("category", spec["category"])
    row.setdefault("country", spec["country"])
    row.setdefault("language", spec["language"])
    row.setdefault("source_type", spec["type"])
    row.setdefault("canonical_url", address)
    event = str(row.get("event_key") or "")
    identity = sha256(
        json.dumps([canonical(row.get("canonical_url") or url), event]).encode()
    ).hexdigest()
    if not isinstance(row.get("hot_label"), str) or not row["hot_label"].strip():
        raise ValueError("No title")
    kind = row.setdefault("article_kind", "article")
    if kind not in {"article", "abstract", "dataset", "lead"}:
        raise ValueError("Unsupported kind")
    if not (row.get("content") or "").strip() and kind not in ("lead", "dataset"):
        raise ValueError("Missing article")
    stamp, day = publication(row)
    row["content_status"] = {
        "article": "complete",
        "abstract": "abstract",
        "dataset": "dataset",
        "lead": "lead",
    }[kind]
    if source == "nature_research" and row.get("fulltext_status") in ("preprint", "accepted_manuscript"):
        row["content_status"] = row["fulltext_status"]
    row["published_precision"] = "instant" if stamp else "day" if day else "unknown"
    row.pop("fetched_at", None)
    # Only content or attribution changes create a revision, not ranking changes.
    stable = {
        k: v
        for k, v in row.items()
        if k not in ("board_rank", "hot_value", "feed_channel", "collection_id", "source_record")
    }
    digest = sha256(
        json.dumps(stable, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    ).hexdigest()
    cur.execute(
        """INSERT INTO content.article(source,identity_key,url) VALUES(%s,%s,%s)
        ON CONFLICT(source,identity_key) DO UPDATE SET last_seen=clock_timestamp() RETURNING id""",
        (source, identity, url),
    )
    article = cur.fetchone()["id"]
    cur.execute(
        "SELECT id,digest,kind FROM content.article_version WHERE article_id=%s ORDER BY id DESC LIMIT 1",
        (article,),
    )
    last = cur.fetchone()
    if last and last["digest"] == digest:
        return last["id"], "unchanged"
    if (last and kind == "lead" and last["kind"] != "lead"
            and not (source == "nature_research" and row.get("fulltext_status") == "retracted")):
        # An index-only crawl must not replace the verified body with a teaser.
        return last["id"], "unchanged"
    cur.execute(
        """INSERT INTO content.article_version(article_id,digest,published_at,published_day,kind,payload)
         VALUES(%s,%s,%s,%s,%s,%s) RETURNING id""",
        (article, digest, stamp, day, kind, Json(row)),
    )
    version = cur.fetchone()["id"]
    for i, attachment in enumerate(row.get("attachments") or []):
        cur.execute("INSERT INTO content.attachment VALUES(%s,%s,%s)", (version, i, Json(attachment)))
    tables = row.get("tables") or []
    if kind == "dataset" and not tables:
        tables = [row.get("data") or {"content": row.get("content", "")}]
    for i, table in enumerate(tables):
        cur.execute("INSERT INTO content.dataset VALUES(%s,%s,%s)", (version, i, Json(table)))
    return version, "updated_articles" if last else "new_articles"


def present(v, full=True, tables=True):
    observation = v.get("observed") or {}
    payload = {} if observation.get("article_kind") == "lead" else v["payload"]
    row = dict(
        {**payload, **observation},
        id=v["article_id"],
        version_id=v["id"],
        fetched_at=v["fetched_at"].isoformat(),
    )
    if not full:
        # New extractors may add full transcripts, code or large arrays. Only return
        # known metadata so a lightweight query can never accidentally include them.
        fields = {
            "id",
            "version_id",
            "source",
            "publisher",
            "category",
            "country",
            "language",
            "source_type",
            "hot_label",
            "hot_url",
            "hot_value",
            "board_rank",
            "article_title",
            "article_kind",
            "article_credit",
            "article_published_at",
            "article_date",
            "published_precision",
            "feed_channel",
            "feed_published_at",
            "canonical_url",
            "original_url",
            "original_publisher",
            "discovery_url",
            "fetched_at",
            "reused_detail",
            "detail_checked_at",
            "event_key",
            "content_status",
            "summary",
            "metadata_source",
            "doi",
            "license",
            "license_url",
            "pdf_url",
            "fulltext_status",
            "fulltext_version", "fulltext_title", "fulltext_source", "fulltext_url",
            "fulltext_id", "fulltext_evidence", "fulltext_authors", "fulltext_license",
            "fulltext_license_url", "license_scope", "version_note", "text_sha256", "related_reading",
            "pdf_pages",
            "pdf_parser",
            "pdf_sha256",
            "lead_reason",
            "archived",
            "period",
            "series_id",
            "seasonally_adjusted",
            "unit",
            "access",
        }
        return {k: v for k, v in row.items() if k in fields}
    if not tables:
        row.pop("tables", None)
    return row


def versions(cur, article, limit=50, offset=0):
    cur.execute(
        "SELECT * FROM content.article_version WHERE article_id=%s ORDER BY id DESC LIMIT %s OFFSET %s",
        (article, limit, offset),
    )
    rows = cur.fetchall()
    if not rows and offset == 0:
        from .jobs import Missing

        raise Missing("Article not found")
    return [present(v) for v in rows]


def search(
    cur, keys, *, since=None, until=None, kind=None, include=False, limit=50, offset=0, datasets=False
):
    filters = ["a.source=ANY(%s)"]
    args = [keys]
    if since:
        filters.append("(v.published_at >= %s OR v.published_day >= %s)")
        args.extend((since, since.date()))
    if until:
        filters.append("(v.published_at < %s OR v.published_day <= %s)")
        args.extend((until, until.date()))
    if kind:
        filters.append("v.payload->>'content_status'=%s")
        args.append(kind)
    if datasets:
        filters.append("EXISTS (SELECT 1 FROM content.dataset d WHERE d.version_id=v.id)")
    cur.execute(
        """SELECT v.* FROM content.article a
        JOIN LATERAL (SELECT * FROM content.article_version WHERE article_id=a.id ORDER BY id DESC LIMIT 1) v ON true
        WHERE """
        + " AND ".join(filters)
        + """ ORDER BY coalesce(v.published_at,v.published_day::timestamptz)
        DESC NULLS LAST,v.id DESC LIMIT %s OFFSET %s""",
        (*args, limit, offset),
    )
    return [present(v, include or datasets) for v in cur.fetchall()]
