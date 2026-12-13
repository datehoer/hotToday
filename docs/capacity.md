# 数据库容量与增长监控

在后台打开 **概况 → 数据库容量**，或直接访问登录后的 `/status#capacity`。展开“查看各部分占用和增速”，可分别看到各部分的大小和最近 7 天、30 天的日均净变化。首次采样就会有占用量。尚无可比数据时显示横线。

## 在本地试用

采样器默认关闭，独立于爬虫和后台。不会自动建表、启动定时任务或改写旧样本。以下命令从项目根目录运行。先按 `config.example.py` 设置本地 `config.py` 和 Python 依赖，确认 `PG_HOST`、`PG_PORT`、`PG_DB` 指向测试数据库。后台继续用自己的 `PGHOST`、`PGPORT`、`PGDATABASE` 和只读账号连接同一个库。

1. 用采样账号做只读预览。预览只需要连接目标库和访问 PostgreSQL 系统目录，不需要安装采样表。

   ```sh
   python -m etl.capacity
   ```

2. 用数据库对象所有者执行一次迁移。把示例库名、角色和端口替换为本地配置。

   ```sh
   psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -p 5432 -U owner -d hotday -f etl/capacity.sql
   ```

3. 用所有者在同一测试库内分别授权。采样器只需要写入聚合值和检查当天是否已采过。后台只读。两者均无需新增业务表内容的读取权限、超级用户权限、服务器文件读取权限或 `pg_monitor` 角色。

   ```sql
   GRANT USAGE ON SCHEMA rank_store TO hottoday_sampler, hottoday_readonly;
   GRANT SELECT (day_utc),
         INSERT (database_bytes, parts, mount_host, mount_path, mount_device, total_bytes, free_bytes)
     ON rank_store.capacity_daily TO hottoday_sampler;
   GRANT SELECT (day_utc, sampled_at, database_bytes, parts, mount_host, mount_path,
                 mount_device, total_bytes, free_bytes)
     ON rank_store.capacity_daily TO hottoday_readonly;
   ```

4. 使用采样账号运行一次，刷新状态页核对时间和占用。如果需要磁盘数据，请在当天首次写入前按下文核对挂载点。

   ```sh
   python -m etl.capacity --apply
   ```

   `sampled` 表示成功写入，`exists` 表示该 UTC 日已有记录，`busy` 表示其他采样器正持有事务锁。后两种情况不会重新测量或覆盖已有样本。失败时退出码为 1，可排查账号、迁移、挂载点和 SQLSTATE 后重试。单条查询限时 5 秒，等锁最多 500 毫秒。

确认结果后，可以让自己的调度器每天调用同一条带 `--apply` 的命令。例如，在已为采样账号设置连接环境变量的 cron 环境中，每天按调度器本地时间 08:15 运行。把路径换成自己的项目路径，凭据保留在受保护的环境配置中。

```cron
15 8 * * * cd /opt/hotToday && /opt/hotToday/.venv/bin/python -m etl.capacity --apply
```

按 PostgreSQL 服务器的 UTC 日期每天保留第一条，跨时区调度时建议固定 UTC 时刻。关闭只需停用这条任务。样本独立于运行日志，默认不自动清理。后台使用带超时的独立只读连接池，容量卡片最多读取最近 31 条记录。缺少迁移或授权时只影响这张卡片。

## 如何读数

切到统一快照后，“最新榜单和暂存快照”合计统计 `current_board`、`board_inbox` 和 `primary_source`。已封存并通过历史核对的暂存行按日释放，保留每个来源最近一份用于回退。原始来源表单列，便于观察切换后旧表是否停止增长。早期样本未安装这两张新表时，这一项只含当时已存在的最新榜单。

- 总量来自 `pg_database_size(current_database())`，覆盖当前库的各表空间。采样器只用系统目录和关系文件大小，不扫描榜单、解压日包或读取向量值。它不统计整个集群的 WAL、其他库、备份或服务器上的其他文件。
- 来源快照按 `public` 下具有 `id`、`data`、`insert_time` 的来源表识别。标题与详情来自 `hot_topic` 和 `hot_topic_detail`，包括表内向量和 TOAST。标题普通索引单列。各已跟踪表的 HNSW、IVFFlat 索引统一列为向量索引，每个索引只算一次。
- 历史包括快照元数据、榜单历史、URL 字典、进度、失败记录和清洗轮次。其余分别统计最新榜单、压缩日包及待办、向量队列、`ops` 运维表。未安装的部分不显示。其他数据库文件按总量减去已跟踪部分计算，包含系统目录与未归类的表。并发写入可能造成瞬时差异，差值为负时不显示这一项。
- 增速使用首尾样本的字节差除以实际经过的天数。7 天和 30 天分别要求连续 8 和 31 个 UTC 日都有对应指标，且实际跨度至少 6.5 天和 29.5 天。缺测、未来时间或口径不全时留空。负数代表净减少。页面标出超过 48 小时的旧样本。删除数据后 PostgreSQL 可能留着空页供后续复用，文件大小未必同步下降。

## 可选的磁盘余量

默认不读取本机磁盘。只有在数据库主机上运行采样器，且已核对 PostgreSQL 所在文件系统时，才指定挂载点。例子中的 `/data` 必须是该主机实际挂载点的绝对路径。先预览确认输出的主机、路径和容量，再在每日命令中加相同选项。

```sh
python -m etl.capacity --db-mount /data
python -m etl.capacity --db-mount /data --apply
```

程序检查本机挂载点是否存在，无法自动证明它存放目标数据库。不要把远程数据库、爬虫容器或后台主机的根目录当成数据库盘。无法核对时省略此选项。页面标明采样主机与路径，显示该文件系统对采样账号可用的空间。多个表空间分布在不同磁盘时这里只代表指定的一块。

只有连续 8 天的主机、挂载点、设备号和总容量一致，样本未过期且整盘可用空间净减少时，才用“最新可用字节数 ÷ 最近 7 天整盘日均减少的可用字节数”估算剩余天数。这个粗略估计包括同盘其他进程的影响，无法预判突发写入或未来扩容。

## 回归验证

```sh
python -m unittest discover -s tests -p 'test_capacity*.py' -v
(cd ops && pnpm test:storage && pnpm test:auth && pnpm typecheck && pnpm lint && pnpm build)
```

数据库集成用例默认跳过。只在独立的本机临时 PostgreSQL 集群内运行，使用本机 Unix socket、管理员 `lab` 和入口数据库 `capacitytest`。用例在该集群内创建随机命名的临时数据库和无登录角色，测试结束后移除。不要指向业务集群。

```sh
HOT_CAPACITY_TEST_DSN='host=/path/to/test/socket port=58612 user=lab dbname=capacitytest' \
  python -m unittest discover -s tests -p 'test_capacity*.py' -v
```
