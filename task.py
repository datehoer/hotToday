# -*- coding: utf-8 -*-
"""每小时一轮: 按 sources/*/source.yaml 逐个抓取并写入源表, 然后增量清洗和向量化,
最后把连续两轮失败的源交给 AI 修复 (repair.py)。

    python task.py                                     跑一轮 (容器每个整点调用)
    python task.py --only weibo_hot_search douyin_hot  只抓不写库, 用来试跑
    python task.py --check                             校验全部 source.yaml, 列出镜像缺的依赖
    python task.py --config                            打印当前生效的配置 (JSON)
    python task.py --config --section sources --page 2 只读取第 2 页源配置
"""
import argparse
from contextlib import closing
import glob
import json
import os
import sys
import time

import psycopg2
from loguru import logger

import config
import plugins
from etl import primary
from collector import boards, network
from etl.history import Metrics
from plugins import redact

PG_CONNECT_TIMEOUT = int(os.getenv("HOT_PG_CONNECT_TIMEOUT", "10"))
OPS_KEEP_DAYS = 30  # ops.round / ops.run 保留天数

def manage_log_files(log_dir, max_logs=10):
    """管理日志文件数量，保留最新的max_logs个文件"""
    try:
        # 获取所有日志文件
        log_pattern = os.path.join(log_dir, 'hot_log_*.log')
        log_files = glob.glob(log_pattern)

        if len(log_files) > max_logs:
            # 按修改时间排序，最新的在前
            log_files.sort(key=lambda x: os.path.getmtime(x), reverse=True)

            # 删除超出数量的旧文件
            files_to_delete = log_files[max_logs:]
            for file_path in files_to_delete:
                try:
                    os.remove(file_path)
                    logger.info(f"删除旧日志文件: {file_path}")
                except Exception as e:
                    logger.warning(f"删除日志文件失败 {file_path}: {e}")

    except Exception as e:
        logger.warning(f"管理日志文件时出错: {e}")


def open_log_file():
    current_time = time.strftime('%Y-%m-%d_%H-%M-%S', time.localtime())
    log_dir = os.getenv("HOT_LOG_DIR", "/opt/hotToday/logs")
    try:
        os.makedirs(log_dir, exist_ok=True)
    except Exception:
        log_dir = os.path.join(os.path.dirname(__file__), "logs")
        os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f'hot_log_{current_time}.log')
    logger.add(
        log_path,
        level=os.getenv("HOT_LOG_LEVEL", "INFO"),
        format="{time:YYYY-MM-DD HH:mm:ss} {level} {message}",
        encoding="utf-8",
        enqueue=True,
    )
    # 管理日志文件数量
    manage_log_files(log_dir, max_logs=10)
    logger.info(f"日志路径: {log_path}")
    logger.info(f"PG connect timeout: {PG_CONNECT_TIMEOUT}s")


logger.remove()
logger.add(sys.stderr, level=os.getenv("HOT_LOG_LEVEL", "INFO"))

# 运维页 (ops.example.com) 读的两张表, 放在 ops schema: 清洗只扫 public 下的源表
OPS_SCHEMA = """
CREATE SCHEMA IF NOT EXISTS ops;
CREATE TABLE IF NOT EXISTS ops.round (
    started_at   bigint PRIMARY KEY,
    finished_at  bigint,
    sources      integer NOT NULL,
    crawl_ms     integer,
    etl_ms       integer,
    new_titles   integer,
    embed_ms     integer,
    embedded     integer,
    embed_failed integer,
    error        text
);
CREATE TABLE IF NOT EXISTS ops.run (
    round_at    bigint NOT NULL REFERENCES ops.round ON DELETE CASCADE,
    source      text NOT NULL,
    name        text NOT NULL,
    status      text NOT NULL,
    items       integer,
    ms          integer,
    error       text,
    finished_at bigint NOT NULL,
    PRIMARY KEY (round_at, source)
);
CREATE INDEX IF NOT EXISTS run_source_idx ON ops.run (source, round_at DESC);
"""
RUN_SQL = ("INSERT INTO ops.run (round_at, source, name, status, items, ms, error, finished_at) "
           "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING")
# 新源第一次写入时自动建表, 结构和已有源表一样 (key 只含小写字母、数字和下划线)
TABLE_SQL = boards.TABLE_SQL


def crawl(cur, spec):
    """抓一个源并写入快照, 返回 (status, items, error)。cur 为 None 时只抓不写"""
    table = spec["key"]
    try:
        data = boards.fetch(spec, plugins)
    except boards.EmptyBoard:
        logger.error(f"{table} data is empty, skip insert")
        return "empty", 0, None
    except Exception as err:
        logger.exception(f"[{table}] fetch error: {err}")
        return "error", None, redact(err)
    try:
        items = len(plugins.extract_items(table, data))
    except Exception:
        items = None
    if cur:
        try:
            boards.save(cur, table, data)
        except Exception as err:
            # PostgreSQL diagnostics can include the entire failed JSONB row.
            logger.error(f"Error inserting into {table}: {type(err).__name__}")
            return "error", items, f"insert: {type(err).__name__}"
    return "ok", items, None


def record(cur, sql, args=None):
    """写运维记录; 失败只打警告, 不影响抓取"""
    try:
        cur.execute(sql, args)
    except Exception as err:
        logger.warning(f"ops record failed: {err}")


def run_round():
    open_log_file()
    run_start = time.monotonic()
    logger.info("task.py start")
    use_inbox = primary.enabled()
    history = os.getenv("HOT_WRITE_HISTORY") == "1"
    specs, bad = plugins.load_sources()
    enabled = [s for s in specs if s["enabled"]]
    logger.info(f"{len(specs) + len(bad)} 个源: {len(enabled)} 个启用, "
                f"{len(specs) - len(enabled)} 个停用, {len(bad)} 个配置错误")
    logger.info("Connecting to PostgreSQL...")
    conn = psycopg2.connect(
        host=config.PG_HOST,
        port=config.PG_PORT,
        user=config.PG_USER,
        password=config.PG_PASSWORD,
        database=config.PG_DB,
        connect_timeout=PG_CONNECT_TIMEOUT,
    )
    # 每个源单独提交: 一个源写库失败不会连累后面的源, 运维页也能看到本轮进度
    conn.autocommit = True
    cur = conn.cursor()
    if history or os.getenv("HOT_WRITE_CURRENT") == "1":
        cur.execute("SET lock_timeout='3s'")
    try:
        if use_inbox:
            primary.check_schema(cur)
        else:
            primary.require_legacy(cur)
    except Exception:
        conn.close()
        raise
    round_at = int(time.time())
    record(cur, OPS_SCHEMA)
    record(cur, "DELETE FROM ops.round WHERE started_at < %s", (round_at - OPS_KEEP_DAYS * 86400,))
    record(cur, "INSERT INTO ops.round (started_at, sources) VALUES (%s, %s)",
           (round_at, len(enabled) + len(bad)))
    # 停用的源每轮也记一行, 运维页才知道一共有哪些源; 配置错误的源记为 error
    for spec in specs:
        if not spec["enabled"]:
            record(cur, RUN_SQL, (round_at, spec["key"], spec["name"], "disabled", None, None,
                                  spec["disabled_reason"], round_at))
    for key, error in bad.items():
        logger.error(f"[{key}] source.yaml 有错: {error}")
        record(cur, RUN_SQL, (round_at, key, key, "error", None, None,
                              redact(f"source.yaml 有错: {error}"), int(time.time())))
    try:
        queued = {}
        if os.getenv("HOTDAY_QUEUE_BOARDS") == "1":
            from collector.scheduler import queued_round
            queued = queued_round([spec["key"] for spec in enabled])
        policies = {}
        if not queued:
            cur.execute("""SELECT EXISTS (SELECT FROM information_schema.columns WHERE
                         table_schema='content' AND table_name='source' AND column_name='network_override')""")
            if cur.fetchone()[0]:
                cur.execute("SELECT source,network_override FROM content.source WHERE network_override <> '{}'::jsonb")
                policies = dict(cur.fetchall())
        for spec in enabled:
            table = spec["key"]
            start = time.monotonic()
            logger.info(f"[{table}] fetch start")
            if table in queued:
                status, items, error, ms = queued[table]
            else:
                with network.using(network.Policy(**policies.get(table, {}))):
                    status, items, error = crawl(cur, spec)
                ms = int((time.monotonic() - start) * 1000)
            logger.info(f"[{table}] {status} items={items} ({ms / 1000:.2f}s)")
            record(cur, RUN_SQL, (round_at, table, spec["name"], status, items, ms, error, int(time.time())))
    except Exception as error:
        logger.exception(f"some error happen: {error}")
    if history:
        record(cur, """INSERT INTO rank_store.crawl_failure (source,round_at,status)
                       SELECT source,round_at,status FROM ops.run
                       WHERE round_at=%s AND status IN ('empty','error') ON CONFLICT DO NOTHING""",
               (round_at,))
    record(cur, "UPDATE ops.round SET crawl_ms = %s WHERE started_at = %s",
           (int((time.monotonic() - run_start) * 1000), round_at))

    errors = []
    # 爬取完成后增量清洗: 新行 upsert 到 hot_topic (独立连接, 失败不影响主流程)
    etl_start = time.monotonic()
    new_titles = None
    try:
        from etl.incremental import run_incremental
        metrics = Metrics()
        new_titles = run_incremental(metrics=metrics)
        if metrics.failed_sources:
            errors.append(f"清洗失败来源 {metrics.failed_sources}")
        if history:
            record(cur, """INSERT INTO rank_store.etl_round
                (round_at,inserted_titles,updated_titles,captures,failed_sources)
                VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                   (round_at, metrics.inserted, metrics.updated, metrics.captures, metrics.failed_sources))
        logger.info(f"ETL done in {time.monotonic() - etl_start:.2f}s, processed titles: {new_titles}")
    except Exception as e:
        logger.exception(f"ETL error: {e}")
        errors.append(f"清洗: {redact(e)}")
    record(cur, "UPDATE ops.round SET etl_ms = %s, new_titles = %s WHERE started_at = %s",
           (int((time.monotonic() - etl_start) * 1000), new_titles, round_at))

    # 日包采用独立连接和短事务。任何错误都不影响采集、清洗或向量任务。
    if history and os.getenv("HOT_SEAL_RAW") == "1":
        try:
            from etl.raw_day import seal_pending
            with closing(psycopg2.connect(
                    host=config.PG_HOST, port=config.PG_PORT, dbname=config.PG_DB,
                    user=config.PG_USER, password=config.PG_PASSWORD, connect_timeout=PG_CONNECT_TIMEOUT)) as archive_conn:
                sealed, pending_failures = seal_pending(archive_conn)
            logger.info(f"封存 {sealed} 个日包，待重试 {pending_failures} 个")
            if pending_failures:
                errors.append(f"日包封存失败 {pending_failures}")
        except Exception as e:
            errors.append(f"日包封存异常 {type(e).__name__}")

    # 新增 title 向量化 (无条件跑: 幂等只处理 embedding IS NULL, 残留失败自动补)
    emb_start = time.monotonic()
    done = failed = None
    try:
        from etl.embedding_backfill import run_embedding_incremental
        done, failed = run_embedding_incremental(limit=8000)
        logger.info(f"Embedding done in {time.monotonic() - emb_start:.2f}s, "
                    f"success {done}, failed {failed}")
    except Exception as e:
        logger.exception(f"Embedding error: {e}")
        errors.append(f"向量化: {redact(e)}")
    record(cur, "UPDATE ops.round SET embed_ms = %s, embedded = %s, embed_failed = %s, finished_at = %s, "
                "error = %s WHERE started_at = %s",
           (int((time.monotonic() - emb_start) * 1000), done, failed, int(time.time()),
            "; ".join(errors) or None, round_at))
    # 放在 finished_at 之后: 运维页不把修复的时间算进这一轮; 修复出错不影响下一轮
    try:
        import repair
        repair.after_round(cur, round_at)
    except Exception as e:
        logger.exception(f"repair error: {e}")
    conn.close()
    logger.info(f"task.py done in {time.monotonic() - run_start:.2f}s")


def try_sources(keys):
    """只抓不写库, 停用的源也能试: python task.py --only weibo_hot_search douyin_hot"""
    specs, bad = plugins.load_sources()
    by_key = {spec["key"]: spec for spec in specs}
    for key in keys:
        if key in bad:
            print(f"{key}: source.yaml 有错: {bad[key]}")
            continue
        if key not in by_key:
            print(f"{key}: sources/ 里没有这个源")
            continue
        start = time.monotonic()
        status, items, error = crawl(None, by_key[key])
        note = "" if by_key[key]["enabled"] else " (已停用)"
        print(f"{key}{note}: {status} items={items} ({time.monotonic() - start:.2f}s) {error or ''}")


def check_sources():
    """校验全部 source.yaml, 有错时返回 1; 也列出镜像里缺的依赖和会把错误藏起来的 except"""
    specs, bad = plugins.load_sources()
    for key, error in bad.items():
        print(f"{key}: {error}")
    lacking = 0
    for spec in specs:
        lack = plugins.missing(spec)
        if lack:
            lacking += 1
            print(f"{spec['key']}: 缺少依赖 {', '.join(lack)}, 要重建镜像")
        for path in sorted((plugins.SOURCES_DIR / spec["key"]).rglob("*.py")):
            if "node_modules" not in path.parts:
                for line in plugins.hides_errors(path.read_text(encoding="utf-8")):
                    print(f"{spec['key']}: {path.relative_to(plugins.SOURCES_DIR)}:{line} "
                          "except 之后返回空数据, 出错会记成 empty")
    enabled = sum(spec["enabled"] for spec in specs)
    print(f"{len(specs) + len(bad)} 个源: {enabled} 个启用, {len(specs) - enabled} 个停用, "
          f"{len(bad)} 个配置错误, {lacking} 个缺依赖")
    return 1 if bad or lacking else 0


def source_configs(folders):
    specs, bad = plugins.load_sources(import_entries=False, folders=folders)
    return [{
        "key": spec["key"], "name": spec["name"], "enabled": spec["enabled"],
        "disabled_reason": spec.get("disabled_reason"), "schedule": spec["schedule"], "timeout": spec["timeout"],
        "retries": spec["retries"], "proxy": spec["proxy"], "type": spec["fetch"]["type"],
        "target": redact(spec["fetch"].get("url") or spec["fetch"].get("entry") or ""),
    } for spec in specs] + [{"key": key, "error": redact(error)} for key, error in bad.items()]


def read_config(section="all", page=1, size=20, search=""):
    """默认保留完整 CLI 输出。运维页先按目录名分页, 只校验本页, 不查询 AI 模型。"""
    result = {}
    if section in ("sources", "all"):
        folders = plugins.source_folders()
        if section == "sources":
            size = min(100, max(1, size))
            result["total"] = len(folders)
            folders = [f for f in folders if search.lower() in f.name.lower()]
            page = max(1, min(page, (len(folders) + size - 1) // size))
            result.update(page=page, matches=len(folders))
            folders = folders[(page - 1) * size:page * size]
        result["sources"] = sorted(source_configs(folders), key=lambda s: s["key"])
        result["proxies"] = {name: redact(url) for name, url in plugins.PROXIES.items()}
        result["keep_days"] = OPS_KEEP_DAYS
    if section == "usage":
        # 全局代理使用情况只在点开时计算, 只给出源标识和名称。
        specs, _ = plugins.load_sources(import_entries=False)
        result["usage"] = {name: [{"key": s["key"], "name": s["name"], "enabled": s["enabled"]}
                                  for s in specs if s["proxy"] == name] for name in plugins.PROXIES}
    if section in ("repair", "all"):
        import repair
        result["repair"] = repair.settings(repair.connect())
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="+", metavar="KEY", help="只抓这几个源, 不写库也不跑清洗")
    parser.add_argument("--check", action="store_true", help="校验 sources/*/source.yaml, 列出镜像缺的依赖")
    parser.add_argument("--config", action="store_true", help="打印当前生效的配置 (JSON)")
    parser.add_argument("--section", choices=["all", "sources", "repair", "usage"])
    parser.add_argument("--page", type=int)
    parser.add_argument("--page-size", type=int)
    parser.add_argument("--search", help="按源标识搜索")
    args = parser.parse_args()
    paging = args.page is not None or args.page_size is not None or args.search is not None
    if not args.config and (args.section or paging):
        parser.error("配置选项需要和 --config 一起用")
    if paging and args.section != "sources":
        parser.error("分页和搜索需要 --section sources")
    if args.check:
        sys.exit(check_sources())
    elif args.config:
        size = args.page_size if args.page_size is not None else 20
        result = read_config(args.section or "all", args.page or 1, size, args.search or "")
        print(json.dumps(result, ensure_ascii=False))
    elif args.only:
        try_sources(args.only)
    else:
        run_round()
