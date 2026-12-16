"""Run a bounded number of independent workers. No open transaction during HTTP."""

import argparse
import asyncio
import logging
import os
import signal
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from psycopg2 import DataError, IntegrityError
from psycopg2.extras import Json

from . import articles, boards, db, detail_cache, diagnostics, jobs, nature, nature_backfill, network, quality, registry
from .transport import FetchError

log = logging.getLogger(__name__)


def safe_error(error, stage):
    if isinstance(error, FetchError):
        return {"stage": stage, "reason": error.reason, "status": error.status, "url": error.url}
    return {"stage": stage, "reason": type(error).__name__}


def clean_errors(errors):
    result = []
    for item in errors[:250]:
        data = {
            k: item[k]
            for k in ("stage", "reason", "status", "channel", "host", "content_type")
            if k in item
        }
        try:
            p = urlsplit(item.get("url") or "")
            if p.scheme == "https" and p.hostname and not p.username:
                query = urlencode(
                    [
                        (k, v)
                        for k, v in parse_qsl(p.query)
                        if k.lower() in ("id", "articleid", "prid", "language")
                    ]
                )
                data["url"] = urlunsplit(("https", p.hostname, p.path, query, ""))[:2048]
        except (TypeError, ValueError):
            pass
        result.append(data)
    return result


def execute(run):
    key = run["source"]
    spec = registry.catalog()[key]
    if not spec["enabled"]:
        raise ValueError("disabled")
    raw = board = None
    if spec["public_board"] and not run["url"]:
        import plugins

        definition = plugins._load(plugins.SOURCES_DIR / key, True)
        if not definition["enabled"]:
            raise ValueError("disabled")
        raw = boards.fetch(definition)
        board = boards.normalize(key, raw)
    rows, stats = [], {}
    site = registry.providers().get(key)
    if site and (raw is None or run["details"]):
        if run["url"] and not registry.permitted(key, run["url"]):
            raise ValueError("route rejected")

        async def load():
            async with asyncio.timeout(int(os.getenv("HOTDAY_SOURCE_TIMEOUT", "240"))) as timer:
                if key == nature.SOURCE and run["details"]:
                    return await nature.collect(site, run, timer.when())
                return await site.collect(
                    key,
                    limit=run["item_limit"],
                    url=run["url"] or None,
                    board=board,
                    include_details=run["details"],
                    **({"recent": run["recent"]} if run.get("recent") is not None else {}),
                )

        try:
            rows, stats = asyncio.run(load())
        except Exception as error:  # noqa: BLE001 - isolate collector faults without logging response bodies
            stats = {"errors": [safe_error(error, "detail" if run["url"] else "collection")]}
    if board is not None:
        stats["board_items"] = len(board)
    return raw, board, rows, stats


def finish(conn, run, raw, board, rows, stats):
    key = run["source"]
    with db.transaction(conn) as cur:
        if raw is not None:
            # The existing primary/legacy writer expects tuple cursors.
            with conn.cursor() as legacy:
                boards.save(legacy, key, raw)
        counts = Counter()
        saved = []
        positions = Counter()
        errors = list(stats.get("errors", []))
        for i, row in enumerate(rows):
            cur.execute("SAVEPOINT item")
            try:
                reuse = {k: row.pop(k) for k in ("reused_detail", "detail_checked_at") if k in row}
                if key == nature.SOURCE and (pdf := run.get("nature_pdfs", {}).get(row.get("doi"))):
                    nature.save(cur, row, pdf)
                version, change = articles.store(cur, key, row)
                if key == nature.SOURCE and run["details"]:
                    nature_backfill.record(cur, run, row, stats)
                channel = row.get("feed_channel") or ""
                observed = {k: row[k] for k in ("feed_channel", "board_rank", "hot_value") if k in row}
                observed.update(reuse)
                if row.get("article_kind") == "lead":
                    # An index observation must not claim a previously stored body was revalidated.
                    observed = {
                        **row,
                        "content_status": "lead",
                        "content": "",
                        "tables": [],
                        "attachments": [],
                    }
                cur.execute(
                    """INSERT INTO content.run_item(run_id,version_id,ordinal,observed,position_in_channel)
                            VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    (run["id"], version, i, Json(observed), positions[channel] + 1),
                )
                if cur.rowcount:
                    saved.append(row)
                    positions[channel] += 1
                    counts[change] += 1
                    counts["bodies"] += int(row.get("article_kind") != "lead")
                    counts["stored"] += 1
            except (ValueError, KeyError, TypeError, OverflowError, DataError, IntegrityError) as exc:
                cur.execute("ROLLBACK TO SAVEPOINT item")
                errors.append(
                    {
                        **safe_error(exc, "store"),
                        "url": row.get("hot_url", "") if isinstance(row, dict) else "",
                    }
                )
            cur.execute("RELEASE SAVEPOINT item")
        success = bool(counts["stored"] or raw is not None)
        if not success and not errors:
            errors.append({"stage": "index", "reason": "empty"})
        # Some registered feeds intentionally return leads. A board with failed details
        # must not satisfy the next full refresh just because the ranking list worked.
        if run["details"]:
            # Failed detail requests can still leave valid leads. Keep the last full batch available.
            needs_body = bool(board) or key in ("ars_ai", "bls")
            stats["details_ok"] = bool(counts["stored"] and (counts["bodies"] or not needs_body))
            if not counts["stored"] and board and not errors:
                errors.append({"stage": "detail", "reason": "empty"})
        stored_kinds = Counter(row.get("article_kind", "article") for row in saved)
        stats = {**stats, **{k: stored_kinds[k] for k in ("article", "abstract", "dataset", "lead")},
                 **counts, "errors": clean_errors(errors),
                 "quality": quality.describe(run, saved, board, errors)}
        cur.execute(
            """UPDATE content.collection_run SET state=%s,finished_at=clock_timestamp(),
                    stats=%s,board=%s WHERE id=%s AND state='running'""",
            (
                "ok" if success else "failed",
                Json(stats),
                Json(board) if board is not None else None,
                run["id"],
            ),
        )


def once():
    # Session advisory lock automatically releases on process/connection loss.
    with closing(db.connect()) as conn:
        with db.transaction(conn) as cur:
            test = diagnostics.claim(cur)
            if not test:
                run = jobs.claim(cur)
                if run:
                    cur.execute(
                        "SELECT network_override FROM content.source WHERE source=%s", (run["source"],)
                    )
                    policy = network.Policy(**cur.fetchone()["network_override"])
                    run["recent"] = detail_cache.load(cur, run)
        if test:
            diagnostics.run_test(conn, test)
            return True
        if not run:
            return False
        try:
            if run["attempts"] > 3:
                finish(
                    conn, run, None, None, [], {"errors": [{"stage": "worker", "reason": "worker_lost"}]}
                )
            else:
                with network.using(policy) as activity:
                    raw, board, rows, stats = execute(run)
                stats["network"] = activity.summary()
                finish(conn, run, raw, board, rows, stats)
        except Exception as exc:  # noqa: BLE001 - always finalize a failed job before taking the next one
            log.warning("run %s source %s failed (%s)", run["id"], run["source"], type(exc).__name__)
            finish(
                conn,
                run,
                None,
                None,
                [],
                {
                    "errors": [safe_error(exc, "worker")],
                    "network": activity.summary() if run["attempts"] <= 3 else {},
                },
            )
        return True


def serve(stop):
    while not stop.is_set():
        try:
            if not once():
                stop.wait(2)
        except Exception as error:  # noqa: BLE001 - isolate collector faults without logging response bodies
            log.error("Worker unavailable: %s", type(error).__name__)
            stop.wait(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--workers", type=int, default=4, choices=range(1, 17))
    args = parser.parse_args()
    with db.transaction() as cur:
        db.sync_sources(cur, registry.catalog())
    if args.once:
        once()
        return
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(serve, [stop] * args.workers))


if __name__ == "__main__":
    main()
