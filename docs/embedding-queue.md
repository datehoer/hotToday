# 向量回填与可选索引

默认沿用原来的回填入口。新库初始化时会建立待回填索引。队列和半精度索引需单独启用。采集进程不会执行迁移，不会删除旧索引，也不会清空或改写已有向量。

## 先在隔离库验证

使用已装 pgvector 的空白本地测试库，用户名为 `lab`，数据库名为 `vectest`。测试连接只接受 Unix socket。以下命令里的目录和端口应指向自己的隔离实例。测试用模拟响应，不会请求外部向量服务。

```sh
export HOT_EMBED_TEST_DSN='host=/path/to/local/socket port=5432 user=lab dbname=vectest'
psql -X "$HOT_EMBED_TEST_DSN" -v ON_ERROR_STOP=1 -f etl/schema.sql
psql -X "$HOT_EMBED_TEST_DSN" -v ON_ERROR_STOP=1 -f etl/embedding_job.sql
psql -X "$HOT_EMBED_TEST_DSN" -f etl/embedding_pending_index.sql
psql -X "$HOT_EMBED_TEST_DSN" -f etl/embedding_half_hnsw.sql
python -m unittest discover -s tests -p 'test_embedding*.py' -v
```

`etl/schema.sql` 仅用于上述空白库初始化。它还会遍历 public 中的表，已有业务库不要为本次升级重跑。未设置 `HOT_EMBED_TEST_DSN` 时只运行离线测试。

## 启用队列

1. 确认目标库已完成向量分表，且 `hot_topic.has_embedding` 与 `hot_topic_embedding` 中的记录一致。旧版单表库需要先单独迁移。随后执行 `etl/embedding_job.sql`。它只创建 `rank_store` 下的队列表及其索引。核对回填账号的 schema 使用权、队列表读写权、主表读取及 `has_embedding` 更新权、向量表读取及插入权，监控账号只需读取队列表。
2. 沿用 `HOT_EMBED_KEY`、原模型 `text-embedding-3-small` 和完整的 `source: title`。确认服务地址、密钥及测试预算后，在测试环境小批试跑。这个命令会真实调用服务。

   ```sh
   HOT_EMBED_QUEUE=1 HOT_EMBED_VERSION=v1 python etl/embedding_backfill.py --limit 128 --batch 16 --concurrency 1
   ```

3. 检查写入量、失败原因和时间，再为同一组调度进程统一设置 `HOT_EMBED_QUEUE=1`。旧入口 `run_embedding_incremental()` 仍返回本轮写入数和失败数。写入包括已验证的结果复用，失败包括待重试、超过上限的任务。被跳过或由其他进程完成的任务不计入写入数。队列缺表或数据库异常会抛给调度端，防止同一轮绕开退避又发送请求。

### 去重、重试与恢复

- 只为 `NOT has_embedding` 的话题建立任务。唯一键使用模型、`HOT_EMBED_VERSION`（默认 `v1`）和最终 UTF-8 输入的 SHA-256，保留大小写、来源和空格。成功记录指向原话题，队列表不重复保存向量。仅当同模型、版本、指纹和原话题的实际输入都相符时才可复用。无生成记录的历史向量不用于复用。
- `pending` 表示待取。工作进程通过 `FOR UPDATE SKIP LOCKED` 领取任务，进入 `running` 并提交 5 分钟租约。请求期间不持有数据库事务。写回须同时满足租约令牌有效、输入未变、原向量仍为空。状态 `succeeded` 与向量同事务提交。空标题、失效话题或已被其他进程填充的记录进入 `skipped`。
- 请求上限为 120 秒。失败进入 `retry`，依次等待至少 1、2、4、8 分钟，实际重试要等后续调度。第 5 次仍失败转为 `failed`，进程中断产生的超期租约也计入尝试次数。服务端已收到请求后进程崩溃，恢复时可能再次计费。令牌可防止迟到的结果覆盖新写入。
- 限流、连接故障等会让本轮在当前并发组完成后停止。单条非法向量不影响同批有效结果。若网关以 400、413、422 拒绝整批，或返回结构异常，该组在下轮重试时逐条发送，隔离坏输入。只记录错误类别，不保存网关响应体。
- 队列每批最多 128 条，每轮最多 128 次请求。达到 10 分钟后不再领取下一组，已发请求会等待正常结束或超时。`--limit` 同时约束本轮筛选、领取量，`--all` 在队列模式下也遵守上述预算，多轮可继续处理积压。旧路径按本轮开始时的最大 ID 前进，每条最多入选一次，单批最多请求 3 次，整组失败即停止。
- 修改版本只影响尚无向量的输入，不能用来切换到与已有向量不兼容的模型。切换前先处理旧版本剩余任务。重试单条永久失败时，先排查原因，再通过 psql 提供确认过的 `job_id` 执行下方更新。不要批量清空向量或修改有效租约。

```sql
SELECT model, version, status, count(*) AS jobs,
       count(*) FILTER (WHERE status = 'running' AND lease_until <= now()) AS expired
FROM rank_store.embedding_job
WHERE status IN ('pending','running','retry','failed')
GROUP BY model, version, status;

UPDATE rank_store.embedding_job
SET status = 'retry', attempts = 0, next_attempt_at = now(), updated_at = now()
WHERE id = :'job_id'::bigint AND status = 'failed'
RETURNING id, model, version, last_error;
```

**回退**　先等队列进程结束，再关闭 `HOT_EMBED_QUEUE`。保留队列表和已有结果。旧路径会重新处理所有空向量，包含队列中暂停或已经失败的任务。两种模式同时运行可能重复计费。

## 两个索引可分别试用

- `etl/embedding_pending_index.sql` 并发建立 `idx_hot_topic_has_embedding_pending`，只索引空向量行的 ID，供新旧回填路径按 ID 扫描。空向量占比大时，优化器仍可能选择其他计划。
- `etl/embedding_half_hnsw.sql` 要求 pgvector 稳定版本至少 0.8.0 及 `public.hot_topic_embedding.embedding vector(1536)`。使用余弦距离、`m=16`、`ef_construction=64`，并发建立 `public.idx_hot_topic_embedding_half_hnsw`。只在索引中转换为 `halfvec(1536)`，候选精排仍使用原始向量。检索端须单独启用。

先检查可用空间、临时空间、WAL 和长事务。新旧索引并存期间空间及新增向量的写入成本都会增加。两个脚本分别用 psql 自动提交执行，不要用 `-1`、`BEGIN` 或同时在同一张表上建索引。并发构建仍可能受锁和资源限制而失败。脚本会核对索引有效性，遇到同名无效索引应停止切换并交由数据库维护人员检查。可使用以下只读查询验收。

```sql
SELECT extversion FROM pg_extension WHERE extname = 'vector';
SELECT i.indexrelid::regclass, i.indisready, i.indisvalid,
       pg_size_pretty(pg_relation_size(i.indexrelid)), pg_get_indexdef(i.indexrelid)
FROM pg_index i
WHERE i.indrelid IN ('public.hot_topic'::regclass, 'public.hot_topic_embedding'::regclass);
```

启用半精度查询前，按业务时间范围和来源回放，核对精确结果的重合率、返回条数、P95、增量写入耗时及磁盘增长。测试中为核实索引可用性而局部调整的规划参数不能用于生产全局设置。回退检索时关闭相应查询开关，保留原索引和全精度向量。
