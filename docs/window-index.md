# 30 天话题向量窗口

`python -m etl.window_index` 默认只读预览。它按数据库的 UTC 日期减 30 天，取当天零点的 Unix 秒数作为固定下界。例如周一建好后，新话题会自动进入索引。下周一轮换前，索引会多覆盖约一周的数据。查询仍须按请求当时的实际起始秒筛选。错过一次轮换只会让索引变大。

窗口只给 `public.hot_topic` 建部分 HNSW 索引。它保留全部话题、原始 1536 维向量、全量索引和现有检索开关。采集、应用启动和迁移均不会自动建窗口、启用检索或删除索引。每个保留的窗口都会增加写入成本和磁盘占用。

## 先在隔离库试用

在项目根目录安装依赖并按 `config.example.py` 设置测试库。核对 `config.py` 与 psql 连接同一个库。需要 `public` 下的 pgvector 稳定版 0.8.0 或更高、已有的 `hot_topic.embedding vector(1536)` 和 `last_seen bigint`，以及近 30 天至少一个转为半精度后非零的向量。使用专用直连会话，避免事务级连接池。管理进程需要表所有者的索引维护权限和登记表读写权限。后台对照账号仅需原有话题读取权限、`rank_store` 的 USAGE 和 `rank_store.window_index` 的 SELECT。

1. 先预览。未安装登记表时输出 `migration_required: true`。用对象所有者在目标库单独安装元数据，重复执行不会清空登记表。

   ```sh
   python -m etl.window_index --dry-run
   psql -X -v ON_ERROR_STOP=1 -h /path/to/socket -U owner -d hotday -f etl/window_index.sql
   ```

2. 检查目标表空间、临时空间、WAL、复制延迟和长事务。需要同时容纳原有索引、当前窗口、回退窗口和新候选。先在隔离库实测峰值并留余量。可在数据库主机通过 Unix socket 连接，传入核实过的实际挂载点和最低可用 GiB。下例的 50 只是演示值，按实测调整。两个参数必须一起使用。程序在操作前检查一次本机余量，无法确认该挂载点是否属于数据库，也不会预留空间或监控构建中的增长。远程连接省略这两个参数，另行核实数据库主机的空间。

   ```sh
   python -m etl.window_index --build-only --db-mount /data --min-free-gib 50
   python -m etl.window_index --build-only --db-mount /data --min-free-gib 50 --apply
   ```

3. 检查候选索引。名称应为 `idx_hot_topic_window_<cutoff>`，登记 OID 应对应同名索引。程序校验目标表、有效和就绪状态、表达式、余弦算子类以及完整谓词。谓词固定为 `embedding IS NOT NULL AND last_seen >= <cutoff>`。索引使用 `embedding::halfvec(1536)`、`m=16` 和 `ef_construction=64`。登记表的 `active` 只控制应用认可哪个窗口。PostgreSQL 仍可自行选择任一可用索引。

   ```sql
   SELECT w.index_name, w.cutoff, w.active, w.created_at, w.last_activated_at, w.index_oid,
          c.relname, i.indisvalid, i.indisready, i.indislive,
          pg_size_pretty(pg_relation_size(c.oid)), pg_get_indexdef(i.indexrelid)
   FROM rank_store.window_index w
   LEFT JOIN pg_class c ON c.oid = w.index_oid
   LEFT JOIN pg_index i ON i.indexrelid = w.index_oid
   ORDER BY active DESC, last_activated_at DESC NULLS LAST, cutoff DESC;
   ```

4. 用上一步返回的实际截止秒替换 `$CUTOFF`。省略 `--apply` 可先预览。切换前会在同一事务内再次核对 OID、索引定义以及是否覆盖完整的最近 30 天。切换失败会保留旧的活跃记录。应用侧的 `HOTRANK_WINDOW_SHADOW` 仍默认关闭，另按 hot-rank-web 的 `docs/window-shadow.md` 启用后台对照。观察实际执行计划、前八条结果重合率、样本量、超时占比、P95、写入延迟和磁盘增长。

   ```sh
   python -m etl.window_index --activate "$CUTOFF"
   python -m etl.window_index --activate "$CUTOFF" --apply
   ```

## 每周轮换与回退

完成演练后，可让已有调度器每周一低峰期调用一次。以下 cron 例子按调度器时区 03:15 运行，建议固定为 UTC。替换项目路径、挂载点和空间门槛。凭据保留在受保护的配置中。

```cron
15 3 * * 1 cd /opt/hotToday && /opt/hotToday/.venv/bin/python -m etl.window_index --apply --db-mount /data --min-free-gib 50
```

- 这条命令并发新建、登记并切换窗口。同一 UTC 日重跑会复核已有索引，已激活时返回 `current`。需要每次人工验收时给定时命令增加 `--build-only`。任务持有跨事务的会话锁。重复任务返回 `busy`，不修改数据库。其他维护工具也应协调使用 `pg_try_advisory_lock(hashtext('rank_store.window_index'), 1)`，避免同时改动表和登记信息。
- **回退**　先停用定时任务。用上一条已激活记录的截止秒执行 `python -m etl.window_index --activate "$PREVIOUS_CUTOFF" --apply`。切换和回退都不会改写话题。没有可用回退窗口时关闭 API 的后台对照开关，原有检索仍可使用。
- **清理**　没有自动删除。检查上面的登记表后，先运行 `python -m etl.window_index --retire "$OLD_CUTOFF"`，再给同一命令添加 `--apply`。每次只处理一个已登记、早于活跃窗口的索引，保留活跃窗口和最近一次使用的回退窗口。未激活过的候选不能充当回退窗口。命令会检查三个索引的定义和 OID，再把待清理索引临时改为随机名、复核身份并并发删除，最后清理这一条登记记录。不要按名称前缀批量删除。

## 失败排查

锁等待最多 3 秒，构建限时 2 小时，其他单条语句限时 30 秒。并发建索引允许普通读写继续，仍可能等待长事务或与其他维护操作冲突。失败退出码为 1。检查 SQLSTATE、`pg_stat_progress_create_index` 和以下目录信息。不要通过手工改活跃标记绕过校验。

```sql
SELECT c.oid, c.relname, i.indisvalid, i.indisready, i.indislive, pg_get_indexdef(c.oid)
FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
WHERE i.indrelid = 'public.hot_topic'::regclass AND c.relname ~ '^idx_hot_topic_(window|retiring)_';
```

构建中止可能留下无效索引，或已建好但未登记的同名索引。程序遇到这类对象会停止，不会接管或覆盖。清理中止时，可能留有 `idx_hot_topic_retiring_...` 临时名或一条指向已删除对象的非活跃记录。停止同一维护任务，按 OID 对照两条查询，请数据库维护人员核准对象、状态和依赖后再修复。未确认身份时保留现场。

## 本地回归

未设置测试连接时只跑离线用例。完整用例要求独立的本机 PostgreSQL 测试集群、Unix socket、可建库的 `lab` 角色、入口库 `windowtest` 以及 pgvector。用例会新建随机命名的临时数据库并在结束后移除。不会连接外部向量服务。

```sh
HOT_WINDOW_TEST_DSN='host=/path/to/test/socket port=56186 user=lab dbname=windowtest' \
  python -m unittest discover -s tests -p 'test_window_index.py' -v
```
