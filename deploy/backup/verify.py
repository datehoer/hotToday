"""Run only inside a new, network-disabled PostgreSQL 16 recovery lab."""

import hashlib
import json
import sys
from pathlib import Path

import psycopg2
import zstandard
from psycopg2 import sql

from restore import require


def windows(cur, expected):
    cur.execute(
        "SELECT index_name,cutoff,active FROM rank_store.window_index ORDER BY index_name FOR UPDATE"
    )
    rows = cur.fetchall()
    require(
        [list(w) for w in rows] == expected
        and 1 <= len(rows) <= 2
        and sum(w[2] for w in rows) == 1,
        "windows",
    )
    cur.execute("""SELECT c.relname FROM pg_class c WHERE c.relnamespace='public'::regnamespace
    AND (c.relname LIKE 'idx_hot_topic_window_%' OR c.relname='idx_hot_topic_embedding')""")
    require(
        {a[0] for a in cur.fetchall()} == {w[0] for w in rows}, "unexpected indexes"
    )
    for name, cutoff, active in rows:
        require(
            name == "idx_hot_topic_window_" + str(cutoff) and cutoff > 0, "identity"
        )
        cur.execute(
            """SELECT c.oid,pg_get_expr(i.indpred,i.indrelid) FROM pg_class c
        JOIN pg_index i ON c.oid=i.indexrelid JOIN pg_am am ON am.oid=c.relam
        JOIN pg_opclass op ON op.oid=i.indclass[0]
        WHERE c.relnamespace='public'::regnamespace AND c.relname=%s
        AND i.indrelid='public.hot_topic_embedding'::regclass AND i.indisvalid AND i.indislive AND i.indisready
        AND i.indnatts=1 AND i.indkey[0]=0 AND am.amname='hnsw'
        AND op.opcnamespace='public'::regnamespace AND op.opcname='halfvec_cosine_ops'
        AND pg_get_expr(i.indexprs,i.indrelid)='(embedding)::halfvec(1536)'
        AND c.reloptions @> ARRAY['m=16','ef_construction=64']""",
            (name,),
        )
        oid, pred = cur.fetchone()
        literal = str(cutoff) if cutoff < 2**31 else f"'{cutoff}'::bigint"
        require(
            pred == f"(window_ts >= {literal})",
            "predicate",
        )
        cur.execute(
            "UPDATE rank_store.window_index SET index_oid=%s WHERE index_name=%s",
            (oid, name),
        )
        if active:
            cur.execute("SET LOCAL enable_seqscan=off;SET LOCAL enable_sort=off")
            q = """SELECT topic_id FROM public.hot_topic_embedding WHERE window_ts >= %s
            ORDER BY embedding::halfvec(1536) <=> array_fill(0.01,ARRAY[1536])::halfvec(1536) LIMIT 8"""
            cur.execute("EXPLAIN " + q, (cutoff,))
            require(any(name in row[0] for row in cur.fetchall()), "window plan")
            cur.execute(q, (cutoff,))
            require(len(cur.fetchall()) == 8, "window search")
            cur.execute("SET LOCAL enable_seqscan=on; SET LOCAL enable_sort=on")
    return len(rows)


def check(cur, m):
    meta = m["metadata"]
    cur.execute("""SELECT current_database(),current_setting('listen_addresses'),current_user,
        current_setting('server_version_num')::int/10000,inet_server_addr()""")
    require(
        cur.fetchone() == ("hotday_lab", "", "lab", 16, None),
        "isolated local lab required",
    )
    cur.execute(
        "SET LOCAL search_path=pg_catalog,public;SET LOCAL statement_timeout='180s'"
    )
    cur.execute("SELECT schemaname,relname FROM pg_stat_user_tables")
    rows = {}
    for schema, table in cur.fetchall():
        cur.execute(
            sql.SQL("SELECT count(*) FROM {}.{}").format(
                sql.Identifier(schema), sql.Identifier(table)
            )
        )
        rows[schema + "." + table] = cur.fetchone()[0]
    require(rows == meta["rows"], "row counts")
    print("all tables match", len(rows), sum(rows.values()), flush=True)
    cur.execute("""SELECT count(*),count(*) FILTER(WHERE NOT (indisvalid AND indisready AND indislive))
      FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_namespace n ON n.oid=c.relnamespace
      WHERE n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')""")
    require(cur.fetchone() == (meta["indexes"], 0), "indexes")
    cur.execute("SELECT count(*) FROM pg_constraint WHERE NOT convalidated")
    require(cur.fetchone()[0] == 0, "constraint")
    cur.execute(
        """SELECT (SELECT count(*) FROM public.hot_topic WHERE NOT has_embedding),
                  (SELECT count(*) FROM public.hot_topic_embedding WHERE vector_dims(embedding)<>1536)"""
    )
    pending, invalid = cur.fetchone()
    require(invalid == 0, "embedding dimensions")
    cur.execute("""SELECT count(*) FROM rank_store.capture c LEFT JOIN
    (SELECT capture_id,sum(cardinality(topic_ids)) n FROM rank_store.board_history GROUP BY 1) b ON c.id=b.capture_id
    WHERE coalesce(b.n,0)<>c.item_count""")
    require(cur.fetchone()[0] == 0, "history")
    cur.execute("""SELECT count(*),count(*) FILTER(WHERE b.source IS NULL OR raw.source_row_id IS DISTINCT FROM b.source_row_id
        OR raw.payload IS DISTINCT FROM b.payload OR to_regclass(s.sequence_name) IS NULL)
        FROM rank_store.primary_source s LEFT JOIN rank_store.current_board b USING(source)
        LEFT JOIN LATERAL (SELECT source_row_id,payload FROM rank_store.board_inbox WHERE source=s.source
        ORDER BY captured_at DESC,source_row_id DESC LIMIT 1) raw ON true WHERE s.active""")
    boards, bad = cur.fetchone()
    require(boards > 0 and not bad, "boards or sequences")
    cur.execute(
        """SELECT count(*) FROM content.article_version v JOIN content.article a ON a.id=v.article_id JOIN content.source s ON s.source=a.source"""
    )
    require(
        cur.fetchone()[0] == rows["content.article_version"] > 0, "article versions"
    )
    cur.execute(
        "SELECT count(*) FROM content.dataset d JOIN content.article_version v ON v.id=d.version_id"
    )
    require(cur.fetchone()[0] == rows["content.dataset"], "dataset")
    n = windows(cur, meta["windows"])
    cur.execute(
        """SELECT t.id FROM public.hot_topic t
       JOIN public.hot_topic_embedding e ON e.topic_id = t.id
       WHERE t.last_seen>=%s
       ORDER BY e.embedding <=> array_fill(0.01,ARRAY[1536])::vector(1536) LIMIT 8""",
        (meta["epoch"] - 86400,),
    )
    require(len(cur.fetchall()) == 8, "exact search")
    packs = 0
    with cur.connection.cursor("rawpacks") as it:
        it.itersize = 40
        it.execute(
            "SELECT source,day_utc,row_count,raw_bytes,compressed_bytes,checksum,payload,verified_at,codec,format_version FROM rank_store.raw_day"
        )
        for source, day, count, length, size, h, payload, verified, codec, v in it:
            require(
                verified
                and v == 1
                and codec == "zstd-3"
                and size == len(payload)
                and 0 < length <= 64 * 1024**2
                and zstandard.frame_content_size(payload) == length,
                "pack size",
            )
            b = zstandard.ZstdDecompressor().decompress(
                payload, max_output_size=length, allow_extra_data=False
            )
            require(
                len(b) == length
                and hashlib.sha256(b).hexdigest() == h
                and b.count(b"\n") == count
                and json.loads(b.split(b"\n", 1)[0])
                == ["rank_store", 1, source, day.isoformat()],
                "day pack",
            )
            packs += 1
    require(packs == rows["rank_store.raw_day"], "packs")
    return dict(
        id=m["id"],
        sha256=m["sha256"],
        tables=len(rows),
        rows=sum(rows.values()),
        indexes=meta["indexes"],
        boards=boards,
        day_packs=packs,
        topics=rows["public.hot_topic"],
        missing_embeddings=pending,
        windows=n,
        articles=rows["content.article"],
        versions=rows["content.article_version"],
        datasets=rows["content.dataset"],
        attachments=rows["content.attachment"],
    )


if __name__ == "__main__":
    manifest = json.loads(Path(sys.argv[1]).read_bytes())
    require(Path(sys.argv[2]).is_absolute(), "socket")
    with (
        psycopg2.connect(
            host=sys.argv[2], dbname="hotday_lab", user="lab", port=58642
        ) as conn,
        conn.cursor() as cur,
    ):
        result = check(cur, manifest)
    print(json.dumps(result, sort_keys=True))
