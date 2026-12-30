# 30 天话题向量窗口

`python -m etl.window_index` 默认只读预览。它按数据库的 UTC 日期减 30 天，取当天零点的 Unix 秒数作为固定下界。例如周一建好后，新话题会自动进入索引。下周一轮换前，索引会多覆盖约一周的数据。查询仍须按请求当时的实际起始秒筛选。错过一次轮换只会让索引变大。

窗口只给 `public.hot_topic_embedding` 建部分 HNSW 索引。它保留全部话题、原始 1536 维向量和现有检索开关。轮换只管理登记过的近期窗口。采集、应用启动和迁移均不会自动建窗口、启用检索或删除索引。每个保留的窗口都会增加写入成本和磁盘占用。

## 先在隔离库试用

在项目根目录安装依赖并按 `config.example.py` 设置测试库。核对 `config.py` 与 psql 连接同一个库。需要 `public` 下的 pgvector 稳定版 0.8.0 或更高、已有的 `hot_topic_embedding.embedding vector(1536)` 和 `hot_topic_embedding.window_ts bigint`，以及近 30 天至少一个转为半精度后非零的向量。使用专用直连会话，避免事务级连接池。管理进程需要表所有者的索引维护权限和登记表读写权限。后台对照账号仅需话题表与向量表的读取权限、`rank_store` 的 USAGE 和 `rank_store.window_index` 的 SELECT。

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

3. 检查候选索引。名称应为 `idx_hot_topic_window_<cutoff>`，登记 OID 应对应同名索引。程序校验目标表、有效和就绪状态、表达式、余弦算子类以及完整谓词。谓词固定为 `window_ts >= <cutoff>`。`window_ts` 按 Unix 时间每 604800 秒分段，取话题最近出现时间所在时段的结束边界。查询仍用 `hot_topic.last_seen` 精确过滤。索引使用 `embedding::halfvec(1536)`、`m=16` 和 `ef_construction=64`。登记表的 `active` 只控制应用认可哪个窗口。PostgreSQL 仍可自行选择任一可用索引。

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

## 自动轮换与回退

`python -m etl.weekly_window` 使用原有登记表和管理锁。按最近一个 UTC 周日零点向前取 30 天，同一周期重复执行复用已有窗口。如果有更新的人工激活窗口，就保留它。仅在带 `--apply` 时写入。单次手动命令 `etl.window_index` 仍以当天 UTC 零点计算，不自动清理。

1. 核对本机数据库容器的数据卷、宿主机挂载点、目标库和 `SELECT system_identifier FROM pg_control_system()`。专用连接需要执行该函数的权限。轮换任务检查集群编号、数据库名、主库状态、默认表空间、数据目录设备号和可用空间。示例适用于本机 Docker 映射 TCP 端口和已核实的本地数据卷。迁移数据库或修改卷后重新核对，禁止仅通过改编号来绕过检查。
2. 配置以下 systemd 示例前，核实服务账号、代码目录、解释器、数据目录、挂载点和空间阈值。将集群编号写入仅管理员可修改的 `/etc/hottoday-window.env`，格式为 `WINDOW_CLUSTER_ID=十进制编号`。数据库凭据沿用本地配置，不放在服务文件或命令参数中。已有库只需确认已安装 `etl/window_index.sql`。在主机上先做只读预览。

   ```sh
   python -m etl.weekly_window --cluster-id "$WINDOW_CLUSTER_ID" --database hotday \
       --data-dir /srv/dbs/postgres-main/data --db-mount / --min-free-gib 16
   ```

3. 将 `deploy/systemd/hottoday-window.service` 和 `hottoday-window.timer` 安装到 `/etc/systemd/system/`。检查预览结果后执行 `systemctl daemon-reload` 和 `systemctl enable --now hottoday-window.timer`。每周日 19:20 UTC（北京时间周一 03:20）运行，错过时补触发。检查 `systemctl list-timers hottoday-window.timer` 和 `journalctl -u hottoday-window.service`。不要再同时安装 cron。
4. 开始前要求可用空间至少 16 GiB。数据库会话限定维护内存 256 MiB，关闭并行建索引。并发创建后复核定义、对象编号、有效状态和时间范围，确认余弦检索计划选择候选且能返回结果，才激活。切换后再校验，保留当前窗口和最近激活过的一个回退窗口。仅淘汰比当前旧且超出保留范围的已登记索引。首次上线只有一个窗口时无需补造第二份。之前手动创建的未激活候选、身份不符或中断残留会使任务失败，需要人工检查。若切换已成功而清理中断，已激活的窗口继续服务。
5. 回退前先停定时器并确认服务已退出。使用 `python -m etl.window_index --activate "$PREVIOUS_CUTOFF"` 预览，再按需添加 `--apply`。没有回退窗口时关闭网站的后台对照，精确搜索仍可工作。手动清理单个较旧的登记窗口使用 `python -m etl.window_index --retire "$OLD_CUTOFF"` 预览，确认后加 `--apply`。

## 可选的全量向量索引

`etl/schema.sql` 初始化时将完整向量存入 `hot_topic_embedding`，不再创建 `idx_hot_topic_embedding`，也不移除已有对象。若发现业务需要全量余弦距离排序，先核对索引是否存在、磁盘、WAL、备份和写入负载，再在维护窗口用 psql 自动提交模式单独运行 `etl/embedding_full_hnsw.sql`。同名对象会让命令停止。老备份可能带有该索引的定义，恢复时应核对清单。逻辑恢复后，核对登记表中的 OID 与重建的索引一致，再开启后台对照和定时器。

## 失败排查

锁等待最多 3 秒，构建限时 2 小时，其他单条语句限时 30 秒。并发建索引允许普通读写继续，仍可能等待长事务或与其他维护操作冲突。失败退出码为 1。检查 SQLSTATE、`pg_stat_progress_create_index` 和以下目录信息。不要通过手工改活跃标记绕过校验。

```sql
SELECT c.oid, c.relname, i.indisvalid, i.indisready, i.indislive, pg_get_indexdef(c.oid)
FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
WHERE i.indrelid = 'public.hot_topic_embedding'::regclass AND c.relname ~ '^idx_hot_topic_(window|retiring)_';
```

构建中止可能留下无效索引，或已建好但未登记的同名索引。程序遇到这类对象会停止，不会接管或覆盖。清理中止时，可能留有 `idx_hot_topic_retiring_...` 临时名或一条指向已删除对象的非活跃记录。停止同一维护任务，按 OID 对照两条查询，请数据库维护人员核准对象、状态和依赖后再修复。未确认身份时保留现场。

## 本地回归

未设置测试连接时只跑离线用例。完整用例要求独立的本机 PostgreSQL 测试集群、Unix socket、可建库的 `lab` 角色、入口库 `windowtest` 以及 pgvector。用例会新建随机命名的临时数据库并在结束后移除。不会连接外部向量服务。

```sh
HOT_WINDOW_TEST_DSN='host=/path/to/test/socket port=56186 user=lab dbname=windowtest' \
  python -m unittest discover -s tests -p 'test_window_index.py' -v
```
