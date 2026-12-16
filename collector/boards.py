"""One board parser and snapshot writer shared by queued and legacy rounds."""

import json
import os
import time

from psycopg2 import sql


class EmptyBoard(Exception):
    pass


TABLE_SQL = 'CREATE TABLE IF NOT EXISTS "{}" (id SERIAL PRIMARY KEY, data JSONB, insert_time BIGINT)'


def fetch(spec, plugins=None):
    if plugins is None:
        import plugins
    from . import network

    if network.effective() == network.Policy():
        data = plugins.fetch(spec)
    else:
        from . import board_http

        data = board_http.fetch(spec, plugins)
    if isinstance(data, dict) and "data" in data:
        data = data["data"]
    if spec["key"] == "yiche" and not plugins.extract_items("yiche", data):
        raise EmptyBoard
    if plugins.empty_board(spec["key"], data):
        raise EmptyBoard
    return data


def normalize(key, data):
    import plugins

    return [
        {"hot_label": title, "hot_url": url, "hot_value": heat, "board_rank": n}
        for n, (title, url, heat) in enumerate(plugins.extract_items(key, data), 1)
    ]


def save(cur, key, data):
    from etl import primary
    from etl.current_board import save_snapshot

    if not primary.enabled():
        cur.execute(TABLE_SQL.format(key))
    save_snapshot(
        cur,
        key,
        json.dumps(data),
        int(time.time()),
        mirror=os.getenv("HOT_WRITE_CURRENT") == "1",
        ordered=os.getenv("HOT_WRITE_HISTORY") == "1",
    )


def previous(cur, key):
    """Read the latest usable pre-migration board before the first queued round."""
    cur.execute(
        "SELECT to_regclass('rank_store.current_board') AS mirror,to_regclass(%s) AS legacy",
        ('public."' + key + '"',),
    )
    tables = cur.fetchone()
    candidates = []
    if tables["mirror"]:
        cur.execute("SELECT captured_at,payload FROM rank_store.current_board WHERE source=%s", (key,))
        candidates.extend(cur.fetchall())
    if tables["legacy"]:
        cur.execute(
            sql.SQL(
                "SELECT insert_time AS captured_at,data AS payload FROM {} ORDER BY insert_time DESC,id DESC LIMIT 1"
            ).format(sql.Identifier("public", key))
        )
        candidates.extend(cur.fetchall())
    for row in sorted(candidates, key=lambda r: r["captured_at"] or 0, reverse=True):
        if row["payload"]:
            return row["captured_at"], normalize(key, row["payload"])
    return None, []
