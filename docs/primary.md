# 切换到统一快照表

`HOT_BOARD_PRIMARY=1` 让采集器把新快照写入 `rank_store.board_inbox`。旧来源表里的行、向量、索引、`hot_topic.id` 和已有 HNSW 都保留。旧来源表不再随每轮采集增长。**切换前先升级全部读者和采集进程，回退时先补回旧表，再关闭开关。**

## 上线前

1. 按[榜单存储说明](rank-storage.md)完成最新榜单、历史、压缩日包的双写验证。确认有可恢复的独立备份，并给回退补写和 WAL 留足空间。先在隔离库演练。已有库不要重跑遍历全部来源的 `etl/schema.sql`。
2. 确认网站、修复脚本、后台与离线任务都已支持统一快照表。网站需要读取 `current_board` 和 `board_inbox`，回退读取仍需保留原来源表权限。排查直接读取或写入旧表的外部程序。
3. 从项目根目录运行下列命令。核对 psql 与 Python 的 `config.py` 指向同一目标。迁移仅创建新表和索引。`check` 用采集账号只读检查已有来源、表结构、依赖权限、序列和行号，失败返回非零。

   ```sh
   psql -X -v ON_ERROR_STOP=1 -f etl/primary.sql
   python -m etl.primary check
   ```

   采集账号需要对 `board_inbox` 有 SELECT、INSERT、UPDATE 和 DELETE 权限。UPDATE 用于锁定待核对的行。对 `primary_source` 需要 SELECT、INSERT 和 UPDATE 权限。旧来源序列需要 SELECT 和调用 `nextval` 的权限。首次接入全新来源会创建空的来源表，供分配行号和回退使用。已经存在的表必须有可恢复的原结构和可安全递增的序列。支持两个来源共用同一个普通 `nextval` 默认值，保留原有行号间隔。工具不重置任何序列。

4. 等所有旧采集和清洗进程结束，记录切换时的 UTC 日期。对同一组进程统一设置以下开关。缺少任一配套开关会拒绝启动。升级后的调度器在仍有已切换来源时拒绝直接切回旧写入。

   ```sh
   export HOT_WRITE_CURRENT=1 HOT_WRITE_HISTORY=1 HOT_SEAL_RAW=1 HOT_BOARD_PRIMARY=1
   ```

## 首轮与跨日核对

每个来源首次成功写入时，采集器记录原序列、首个新行号和旧表最后的采集时间。此后按来源先加锁，再取行号。暂存、行号与成功次数、最新榜单在同一条 SQL 中提交。空榜和采集失败不会更新这些记录。增量清洗先读完检查点后的旧表尾部，再按行号处理新快照。已过切换行号的来源直接读取统一快照表。

下列查询只返回计数。首轮完成后，核对已切换来源数与实际成功采集的来源数。清洗追平后，`awaiting_etl` 应为零。每个已切换来源都应保留能用于兜底的一份原文。

```sql
SELECT count(*) AS switched,
       count(*) FILTER (WHERE coalesce(k.last_id, 0) < p.last_row_id) AS awaiting_etl,
       count(*) FILTER (WHERE NOT EXISTS (
           SELECT 1 FROM rank_store.board_inbox i WHERE i.source=p.source
       )) AS missing_fallback
FROM rank_store.primary_source p
LEFT JOIN public.etl_checkpoint k USING (source)
WHERE p.active;
```

封存按 UTC 日期进行。切换当天把旧表和新快照合成一份日包，迟到的快照会重新登记对应日期。只有日包解压回读、摘要、检查点、历史记录和话题、链接引用都核对通过，才会在同一事务中释放已封存的暂存行。每个来源保留按时间和行号排序后的最新原文，即使之后数日停更。下一次成功清洗会重新检查这条旧快照是否可以释放。遇到超限、未解析出话题、缺失引用或校验失败，保留待处理数据并延后重试。旧表的单日清理和恢复工具会拒绝处理已切换来源。

## 回退

暂停所有采集、清洗和封存进程，等当前事务结束。将 `SINCE` 设为本次切换的 UTC 日期。如果有更早的迟到快照，日期还需前移。命令要求显式日期。可用 `--source douban_movie` 单独核对一个来源，默认检查全部来源。

```sh
python -m etl.primary rollback --since "$SINCE"
python -m etl.primary rollback --since "$SINCE" --apply
python -m etl.primary rollback --since "$SINCE"
```

第一条只读预览要补的行数。第二条按来源分别提交。最后一条应报告需要补写的行数为零。回退会合并已核验日包和仍在暂存表中的原文，包括尚未清洗的快照。它核对本次切换的成功总数、已清洗快照的时间和摘要、旧表的现有行，并按原行号插入缺失内容，回读确认后才将该来源标为已回退。不会覆盖冲突行、删除日包或清空暂存表，也不会调整检查点、话题计数或向量。

日期太晚、日包损坏、覆盖缺失、已有行冲突或无法取得锁时，命令返回非零。当前来源的事务会回滚，已完成的来源保留结果。保持调度暂停，排查问题后可重复执行。全部来源成功后确认下列查询返回零，再将所有采集和清洗进程的 `HOT_BOARD_PRIMARY` 设为 `0`，保留其余三个开关，恢复调度。

```sql
SELECT count(*) FROM rank_store.primary_source WHERE active;
```

## 隔离测试

使用[专用 PostgreSQL 16 和 pgvector 测试库](rank-storage.md#回归测试)，设置 `HOT_STORE_TEST_DSN` 后运行以下命令。测试只接受本机 Unix socket、`lab` 账号和 `storetest` 库，并创建和删除自己的临时数据库。

```sh
python -m unittest discover -s tests -p 'test_primary.py' -v
python -m unittest discover -s tests -p 'test_rank_store.py' -v
```
