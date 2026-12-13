# HotToday 榜单存储、迁移与回退

完成双写验证后，按[统一快照切换与回退](primary.md)上线 `HOT_BOARD_PRIMARY=1`。下文原表写入和双写回退步骤仅适用于切换前。切换后不再往旧表追加榜单，禁止在未补回缺失快照前直接关闭开关。[热索引轮换](window-index.md)是独立的可选操作。

同一个标题可能每小时上榜，链接和热度每次都可能变化。首页只需最新一份榜单。追踪趋势时，按话题 ID 找到它出现在哪次采集、哪个子榜、哪个位置。需要复查原文时，读取该来源对应 UTC 日期的压缩包。

**全部新开关默认关闭。** 新表建立在独立的 `rank_store` 中。已有 `hot_topic.id`、完整向量、来源表、原有索引和网站响应格式继续保留。爬虫启动不会应用迁移、创建向量索引或清理来源数据。双写和回填期间磁盘占用会增加。日包通过校验后仍保留原始行，只有单独运行受限的清理操作才会移除重复明细。

## 数据从哪里来

| 数据 | 记录规则 |
| --- | --- |
| `current_board` | 每个来源一行。完整 JSONB、采集时间和来源行号，按时间再按行号比较。旧记录重放不能覆盖更新的榜单。 |
| `hot_topic` | 沿用来源和标题的唯一键。链接、热度等保留原汇总口径，历史版本从下方表读取。 |
| `capture`、`board_history` | 每个来源行号只登记一次。每个子榜的主题 ID、URL ID、热度、原始数组位置、明确标注的名次放在等长数组中。按话题查历史使用 GIN 索引。 |
| `url_dict` | 完整链接只保存一份，按 SHA-256 查找后复核字符串。链接变化会保留两个版本。 |
| `history_cursor`、`etl_round` | 分别记录已入库的最高来源行号，以及每轮实际新增、更新、快照和失败来源数。最高行号不能证明更早的行已全部回填。 |
| `crawl_failure` | 记录来源、轮次和失败或空榜状态。采集失败不能解释为话题掉榜。旧系统未记录的情况仍然未知。 |
| `raw_pending`、`raw_day` | 按来源和 UTC 日期登记待办，封存时以采集时间、来源行号排序。用 Zstandard 3 压缩，保存版本、条数、长度、SHA-256 和回读校验时间。 |

历史保留多个子榜中的同一标题。计算 `seen_count` 时，同一来源快照内每个标题只加一次，一批中出现多少轮就增加多少次。回填只登记旧检查点以内缺失的历史，保留原有话题的次数、时间和向量。过去的批次计数偏差不会被猜测性地补到主表。精确历史以实际入库的快照为准。

`positions` 从 1 开始，过滤无效条目后保留原位置。`ranks` 仅记录条目明确给出的正整数 `rank`。递归兜底提取没有可靠位置时保留空值。原文可还原数据库实际保存的 JSONB，无法恢复采集时已经去掉的 HTTP 包装。旧快照按回填时的提取规则解析。

## 分阶段启用

先在隔离库演练。确认当前备份可恢复、磁盘与 WAL 有余量，核对部署机与仓库的差异，保留服务器的本地修改。爬虫镜像、独立运行脚本的 Python 环境都要按 `requirements.txt` 安装依赖，包含新增的 `zstandard`。命令从项目根目录运行，Python 使用 `config.py`，psql 使用它自己的连接配置，执行前核对两者指向同一目标。

1. 已有数据库只应用需要的增量文件。不要为了本次升级重跑旧版 `etl/schema.sql` 中遍历所有来源并创建索引的部分。三个脚本可分别应用，第三份只用于向量队列。

   ```sh
   psql -X -v ON_ERROR_STOP=1 -f etl/current_board.sql
   psql -X -v ON_ERROR_STOP=1 -f etl/history.sql
   psql -X -v ON_ERROR_STOP=1 -f etl/embedding_job.sql
   ```

   确认采集和清洗账号能访问对应 schema、读写相关表并使用序列。封存需要更新日包和移除已完成的待办。爬虫日常运行不需要对来源表的 DELETE 权限。网站读取账号只需新增 schema 的 USAGE 和 `current_board` 的 SELECT。监控按[只读授权说明](../ops/README.zh-CN.md#采集存储)配置，不需要读日包原文。

2. 先打开采集端 `HOT_WRITE_CURRENT=1`。新快照和最新榜单在一条 SQL 内提交，任一写入失败均回滚该来源本次写入并记录错误。已有快照和其他来源不受影响。空榜或多子榜全部为空时跳过。若需预填，先看候选行号，再写入。

   ```sh
   python -m etl.storage seed --source douban_movie
   python -m etl.storage seed --source douban_movie --apply
   ```

   待启用来源覆盖和内容核对通过，再开 `hot-rank-web` 的 `HOTRANK_READ_CURRENT=1`。Redis 未命中时批量读。超过 90 分钟、未来时间、缺失、整榜解析失败或查询超时会回退到来源表。原始明细始终保留最新榜单。自动修复也支持新表和原表回退。

3. 等旧采集进程结束，再统一启用 `HOT_WRITE_HISTORY=1`。同源并发采集在分配行号前串行进入写入步骤。清洗按来源分批提交，每批最多 500 条快照。历史、话题更新、待办和 `etl_checkpoint` 在同一事务内，异常时一起回滚。两种清洗模式共用来源锁。外部绕过爬虫的写入不遵守此锁，须另行核对缺口。

   先观察一轮新写入。旧快照可按来源逐批回填。只读预览返回缺失的已清洗快照数，应用时每批最多 100 条，每批单独提交，可以中断后继续。无旧检查点的来源先运行正常增量清洗。确认单源正常后，`seed` 和 `backfill` 可用 `--all` 按来源顺序运行。

   ```sh
   python -m etl.storage backfill --source douban_movie
   python -m etl.storage backfill --source douban_movie --batches 2 --apply
   python -m etl.storage backfill --source douban_movie
   python -m etl.storage topic --topic-id 123
   ```

   最后一条按时间倒序列出至多 100 次上榜记录，包括当时的链接、热度和名次。旧的 `etl/backfill.py --include-archived` 合并未清理明细与日包，按行号去重，只为已过检查点的快照补缺失话题。它不承担紧凑历史迁移。

4. 确认压缩依赖可用后，打开 `HOT_SEAL_RAW=1`，同时保留历史写入。每轮清洗后用独立连接最多处理 12 个已结束的来源日包，20 秒后停止领取下一份。失败只延后对应来源和日期，按 1、2、4、8、16 小时退避，保留原明细。迟到的采集会重新登记日期，把旧包和新增行合并为下一版。旧版本在事务提交前持续可读。发布后不长期保留同一天的多个副本。

   也可手动按日操作。下方的 `DAY` 填已结束的 UTC 日期。预览返回拟生成版本和快照数，`verify` 重新读取、解压并校验已有日包。校验覆盖版本、来源、日期、长度、哈希、行数、顺序和行号唯一性。单个日包的原始编码上限为 64 MiB、10,000 行，超限保留原表并报错。

   ```sh
   python -m etl.storage seal --source douban_movie --day "$DAY"
   python -m etl.storage seal --source douban_movie --day "$DAY" --apply
   python -m etl.storage verify --source douban_movie --day "$DAY"
   ```

5. 向量队列和索引可以独立验证。详见[任务租约、失败重试与索引](embedding-queue.md)以及配套网站的 `docs/rank-reads.md`。先验证待生成部分索引。半精度 HNSW 需要新旧索引共存的空间，不能由应用启动时创建。保留原始向量和全精度索引。小范围走精确查询，大范围开关单独控制。

## 旧明细清理和恢复

批量维护请先阅读[受限清理和独立恢复核验](retention.md)。新入口默认只读，执行前要求恢复清单和签名，按指定来源和日期逐日复核。下方旧命令用于单日人工处理，不检查签名，不能用来替代自动流程。清理会保护最新有效内容及最大行号，拒绝仍在等待封存的日期。有并发写入时立即放弃获取表锁。已获得锁时新写入可能短暂等待。

`compact` 和 `restore` 必须指定单个来源和日期，不接受 `--all`。下列命令均为**只读预览**。只在独立备份、日包校验、历史抽查、来源表消费者清单和恢复演练都确认后，才对选定命令附加 `--apply`。日包与原始行在同一个库里，不能替代异地备份。

```sh
python -m etl.storage compact --source douban_movie --day "$DAY"
python -m etl.storage restore --source douban_movie --day "$DAY"
```

清理至少保留今天和最近七个完整 UTC 日。操作会锁定目标行，重新解压日包并比对行号、时间和 JSONB 文本，同时核对采集摘要、历史条数、检查点和最新榜单。含额外业务列、非空来源向量、身份列不允许显式恢复、缺少主键、存在触发器或依赖等情况会被拒绝。不会清理 `hot_topic`、旧向量、最新榜单或历史数组。删除明细后 PostgreSQL 可以复用空间，系统空闲磁盘未必马上增加。

恢复仅补回缺失行号，已有行不一致时拒绝覆盖，插入后回读核对。工具用于原库原表恢复，不重置序列。若只回滚到旧读取逻辑，最近榜单仍在来源表。依赖旧全量明细的程序则需要先恢复相关日期。**先关网站新读，再关采集双写**。停用封存后再停用历史，保留新表和备份。重新开启后用 `backfill` 补齐停用期间的历史。向量回退先排空队列工作进程，避免两套生成器同时请求。

## 回归测试

离线测试不需要在线采集、真实模型密钥或生产数据库。集成测试使用一次性 PostgreSQL 16 和 pgvector，专用本地 Unix socket、账号 `lab` 和空库 `storetest`。测试账号需能创建临时测试库及 vector 扩展，结束后测试会移除自己创建的数据库。向量用例另用 `vectest`，参见向量文档。

```sh
python -m unittest discover -s tests -v
export HOT_STORE_TEST_DSN="host=/path/to/private/socket port=56478 user=lab dbname=storetest"
python -m unittest discover -s tests -p 'test_rank_store.py' -v
```

后台的“概况 → 采集存储”会显示当前榜单、历史进度、已结束日期的待办与失败数、压缩和向量队列。后台只读元数据，日包校验需要另行执行上面的 `verify`。

[数据库容量与增长监控](capacity.md)使用独立日采样。未安装日采样表或没有权限时，容量卡片会提示原因，不会触发在线扫描或阻止其他指标显示。
