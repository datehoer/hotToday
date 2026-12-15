# hotToday 内部采集服务

热榜、订阅、机构网站、文章和数据表由 hotToday 采集。网站和杂志程序可以查询已有数据、要求刷新、等待结果、冻结一次选稿。公网网站保留自己的展示、搜索、选题和排版逻辑。

| 工作 | 入口 | 验证方式 |
|---|---|---|
| 统一执行与内部接口 | [API](../api/main.py)、[执行器](../collector/worker.py)、[热榜适配](../collector/boards.py) | 比较按需刷新与原有整点任务的热榜数据 |
| 版本与快照 | [数据结构](../etl/content.sql)、[快照](../collector/snapshots.py) | 同一快照下载两次，用 `cmp` 比较 |
| 迁移 33 个杂志来源 | [8 项问题与验证记录](content-press.md) | 33 种详情模板、栏目隔离、付费墙和超时 |
| 优先采集的 10 个来源 | [入口、数据口径和限制](content-priority.md) | 更新日志、营收、监管文件、评测工作簿和 BLS 序列 |
| 调度、后台和其余 20 个来源 | [扩展来源逐项记录](content-expansion.md)、[运维后台](../ops/README.zh-CN.md) | 分源频率、质量、历史版本、失败条目和重试 |

目录有 107 个热榜源和 63 个杂志来源，其中 6 个共用，按键去重共 164 个。默认配置下 103 个热榜启用，60 个杂志来源启用。注册和启用只表示程序支持该来源。网络能否访问、能否取得正文，请看运行记录。6 个共用来源由同一任务先收热榜再取详情。其他杂志来源不会出现在公开热榜里。

[BLS、Ars、Nature 和印度快报核验](public-sources-check.md)包含新增数据源、公开论文、订阅限制与浏览器对照。若已配置 subpool，新增的 `bls_data` 默认通过该出口访问，显式直连设置优先。

可仅给 worker 配置 `HOTDAY_BLS_API_KEY`。配置后，`bls_data` 将 CPI-U、失业率和非农就业总量合并为一次注册查询。未配置时沿用单序列匿名查询。可查阅[注册接口实测与配置](public-sources-check.md#注册接口实测与配置)。`bls` 新闻稿和订阅单独采集。

## 运行服务

使用 Python 3.12 和当前项目的 PostgreSQL。先按[项目说明](../README.zh-CN.md)准备 `config.py` 和原热榜依赖，新库先完成原有热榜初始化。安装更新后的 `requirements.txt`。单独跑内容服务时可以用 `HOTDAY_DATABASE_URL` 指定 PostgreSQL 连接，未配置则沿用 `config.py`。整点热榜和队列共用时必须指向同一个库。数据库迁移只在 `content` 下创建表、索引和视图，可重复执行。热榜采集仍通过现有写入函数保存原始榜单，已有的主存储、历史、ETL、向量和修复开关继续生效。

在 hotToday 的本机环境里准备两个不同的随机令牌，可各运行一次 `openssl rand -hex 32`。用受保护的环境变量或本地 `.env` 注入，变量名见 [示例](../.env.example)。不要把真实令牌填入示例、URL、浏览器端变量或刊物目录。直接执行 Python 时由进程管理器加载环境变量，Compose 会加载配置中的 `env_file`。

在仓库根目录先执行迁移，然后分别运行三个常驻进程。

```sh
python -m collector.db
python -m uvicorn api.main:app --host 127.0.0.1 --port 7547
python -m collector.worker --workers 4
python -m collector.scheduler
```

- API 和 worker 启动时同步来源目录。修改来源代码、授权或配置后重启这三个进程。遇到缺失或相同的两个令牌，API 会拒绝请求。
- `python -m collector.worker --once` 最多领取一个任务。`python -m collector.scheduler --once` 会给**所有到期且启用的内部来源**排队，首次启动大部分来源都已到期。小范围试跑时先只启动 API 和 worker，显式提交来源。
- 调度器每 30 秒检查到期时间，默认按来源配置执行。订阅和 AI 机构通常 30 分钟，经济机构、工作簿与归档更新频率见各来源的 `interval_seconds`。后台可改为 5 分钟至 30 天，恢复默认值会清除覆盖项。
- 原热榜仍由整点 `task.py` 统一发起。设置 `HOTDAY_QUEUE_BOARDS=1` 后，整点程序向队列提交、等待并记录结果，再继续原有 ETL。自定义了采集间隔的热榜也由调度器检查，整点任务可复用有效数据。默认关闭桥接，`python task.py --only ...` 仍是只读试跑。
- 默认 4 个工作线程，支持 1 至 16 个。一次采集持有按来源划分的 PostgreSQL 会话锁，联网期间不开事务。不要在 worker 前面用事务级连接池。数据库连接中断会释放锁，其他 worker 可重新领取，连续 3 次中断后记录失败。正在执行的其他来源可继续。热榜未设置覆盖项时沿用原插件的代理、超时与重试。文章任务默认有 240 秒的总时限，可用 `HOTDAY_SOURCE_TIMEOUT` 调整。公开新闻源默认对短暂网络错误最多再试两次。BLS 注册 API 只发一次 POST。
- 私有文章仅访问注册的 HTTPS 路径和规定的索引。逐跳校验域名、解析地址、实际连接地址、大小和类型，不使用环境代理，不向重定向后的其他主机转发鉴权头。只应在回环地址或私有网络提供本服务。跨机器连接应通过受控的 HTTPS 入口。禁止把内部路由透传到公网。
- SEC 需要可联系的真实身份。CNA 需要 RSS 用途许可。Artificial Analysis 需要授权和密钥。三者默认关闭，具体变量和访问范围见上述两份新增来源文档。

## 与网站一起部署

在同级的 `hot-rank-web` 仓库使用 `docker-compose.collector.yml` 叠加现有配置。沿用 Linux 主机网络，采集 API 仅绑定回环。先备份数据库并在测试环境验证同库配置。设置 hotToday 本机 `.env` 中的两种令牌，网站的 `.env.hotday.local` 只需 `HOTDAY_WRITE_TOKEN`。该令牌供服务器端的采集和文章解析调用。读取服务状态的独立程序只应获得 `HOTDAY_READ_TOKEN`。

```sh
cd ../hot-rank-web
docker compose -f docker-compose.yml -f docker-compose.collector.yml config --quiet
docker compose -f docker-compose.yml -f docker-compose.collector.yml build hottoday-spider hotrank-api
docker compose -f docker-compose.yml -f docker-compose.collector.yml up -d hottoday-data hottoday-worker
```

迁移进程成功退出后数据 API 和 worker 才会启动。先跑一个小任务并核对数据库，再启用调度、整点桥接和网站。单独部署的 ops 在其服务端环境中设置 `HOTDAY_API_URL` 和两种令牌。

```sh
docker compose -f docker-compose.yml -f docker-compose.collector.yml up -d hottoday-scheduler hottoday-spider hotrank-api
```

回退时先停止调度，等在途整点任务和队列结束。使用原 Compose 文件重新创建网站与整点爬虫，最后停止新增 API 和 worker。不要删除数据卷或 `content` 表。旧刊仍能直接使用已导出的 JSONL。独立运行的客户端需同时撤去两项服务变量才会恢复旧版试跑方式。

```sh
docker compose -f docker-compose.yml -f docker-compose.collector.yml stop hottoday-scheduler
docker compose -f docker-compose.yml up -d --force-recreate hotrank-api hottoday-spider
docker compose -f docker-compose.yml -f docker-compose.collector.yml stop hottoday-data hottoday-worker
```

## 接口速查

所有路径以 `/internal/v1` 开头。用 `Authorization: Bearer <token>` 发送凭证。读令牌只能 GET，写令牌可读和提交。无效凭证返回 401，权限不足返回 403，记录不存在返回 404，参数、路径或任务状态不符合要求返回 422。服务凭证缺失或数据库不可用时返回 503。

| 方法与路径 | 用途 |
|---|---|
| GET `/sources` | 支持 `category`、`language`、`country`、`source_type`。返回来源键、组别、能力、启用状态、频率与最近状态 |
| GET `/sources/{key}`、`/sources/{key}/status` | 采集状态、最近尝试及最近成功时间 |
| GET `/sources/{key}/history`、`/sources/{key}/latest` | 分页运行记录、最近成功的热榜和文章。失败后保留之前的结果，检查 `data_status` |
| PATCH `/sources/{key}/schedule` | 传入 `{"interval_seconds":1800}`。传入 null 恢复默认 |
| GET `/sources/{key}/network` | 读取来源覆盖项、适用范围、代理池是否配置、最近一次对照测试 |
| PATCH `/sources/{key}/network` | 仅更新传入字段，须有写权限。按来源独立保存 |
| POST `/sources/{key}/network/compare` | 传空对象，须有写权限。返回 202 和 `accepted`，用上面的 GET 查询进度 |
| GET `/boards?sources=cbc,spiegel` | 批量读启用的公开热榜。首次队列运行前可读取现有榜单存储 |
| GET `/articles`、`/datasets` | 按逗号分隔的 `sources`、`since`、`until`、`limit`、`offset` 查询。文章还可用来源属性与 `content_status` 过滤，默认仅元数据，`include=content` 取正文。数据集包含有表格的文章 |
| GET `/articles/{id}`、`/articles/{id}/versions` | 单篇最新版本与分页历史 |
| POST `/collections` | 按 `sources` 或 `source_group` 创建任务，返回 202 和 `collection_id` |
| GET `/collections/{id}`、`/collections/{id}/results` | 轮询状态和逐来源结果。使用 `include=metadata` 可省去正文 |
| POST `/collections/{id}/retry` | 仅重新提交失败来源，产生新的任务编号。部分文章失败可从后台单独重试 |
| POST `/articles/resolve` | 传 `source`、`url` 和刷新策略，先匹配已有批量或单篇结果。未注册的地址会被拒绝 |
| POST `/articles/{id}/refresh` | 强制重取单篇。带 `event_key` 的连续记录需刷新来源，避免用一页最新数据覆盖历史事件 |
| GET `/quality?sources=deepmind&days=14` | 最近 1 至 90 天按 UTC 日统计运行、失败、尝试、正文、摘要、线索、数据集以及错误 |
| POST `/snapshots`、GET `/snapshots/{id}` | 创建或读取冻结的版本清单、统计与选项 |
| GET `/snapshots/{id}/export?format=jsonl` | 分页流式输出同一份冻结记录，每行一个 JSON 对象 |

### 单独设置一个来源的采集网络

升级时先执行 `python -m collector.db`，再更新 API、worker、整点程序和运维后台。数据库新增 `content.source.network_override` 和 `content.network_test`，重复执行迁移会保留已有选择。运维后台进入「采集中心 → 来源详情 → 采集网络」。worker 在领取任务时读取设置，旧版整点程序在每轮开始时读取一份。命令行 `--only` 保留本地插件试跑行为。

来源列表与详情提供 `reliability`。按完成时间计算滚动 24 小时、168 小时内已结束的整源任务，`ok_24h / runs_24h` 和 `ok_7d / runs_7d` 表示保存了结果的批次占比。无样本显示空值。单篇解析、网络探测、排队或运行中任务不计入，重复使用缓存的任务不新增批次。已保存摘要的批次可以成功，详情仍可为未请求或失败。

`stats.quality` 单列列表、详情、主要内容类型、仅摘要条数、受限条数、异常数和最新发布日期。摘要是 `lead` 的子集，`summary` 留在元数据内，正文和全文快照不会混入摘要。已确认免费的正文和受限线索同时存在时，若仅有预期的订阅限制，来源仍可显示正常。记录里没有已知发布日期时保持未知。按 UTC 日历日复查新鲜度，Ars、印度快报和 Dawn 默认 7 天，METI、Nature 新闻和 Science 14 天，MAS 和 Nature 研究 30 天，BLS 新闻稿 62 天。超过阈值提示待更新。统计序列的观测月份不充当发布日期。

迁移同时为批量运行历史增加滚动统计索引。旧记录无需回填，新的运行才会产生请求明细和内容分类。

例如，对 `/internal/v1/sources/mistral/network` 发送 PATCH 可以单独设置客户端、出口、请求超时和额外重试次数。

```json
{"client":"aiohttp","route":"direct","timeout_seconds":12,"retries":1}
```

- 客户端可选 `default`、`aiohttp`、`curl_cffi`。出口可选 `default`、`direct`、`subpool`。超时可填 3 至 60 秒，额外重试 0 至 2 次。未提供的字段保持原值。恢复默认发送 `{"client":"default","route":"default","timeout_seconds":null,"retries":null}`。
- 文章通常使用 aiohttp。BLS 新闻目录、RSS、正文和 PDF、Ars AI、印度快报、METI、MAS 默认使用 curl_cffi，其中 BLS 新闻站、METI 和 MAS 使用 Chrome 配套请求头。六家来源的[网络实测和重试说明](content-network-check.md#重试和广告清理)记录了默认等待时间和停止条件。未单独指定出口的普通新闻源默认直连。热榜两个选项都默认时使用原插件。只指定出口时，JSON 榜单使用 curl_cffi，其余可切换榜单使用 aiohttp。专用插件保留会话和原有出口，超时控制单次插件调用。带许可或密钥的 SEC、CNA 和 Artificial Analysis 不参与对照测试。
- 在 API、worker 和整点进程中统一配置 `HOT_PROXY_URL` 或 `config.PROXIES["subpool"]`，环境变量优先。使用带端口的 HTTP 代理地址。后台只显示是否配置，连接和认证状态由实际请求验证。目标 HTTPS 连接保留域名和证书检查，代理只接收已校验的公网地址。不允许从接口传入测试网址、请求头、代理地址或密码。指定代理不可用时该请求失败。
- 仅在 worker 的私有环境文件中设置固定节点。同机部署使用 `hot-rank-web/.env.scraper.local`，修改后重新创建 worker。节点值为十位十六进制标识，基础代理配置仍使用原用户名。客户端保留现有密码和端口，监控只记录 `direct` 或 `subpool`。代理认证链路需使用可信网络。
- `HOTDAY_ARS_SUBPOOL_NODE` 仅供 Ars 单篇与批量正文使用。实际采集固定直连 RSS，详情只走该节点，优先于来源的通用出口选项。未配置时批量仅保留摘要，单篇详情无法使用。节点连接或认证失败后不切换其他出口。
- `HOTDAY_BLS_SUBPOOL_NODE` 仅供 BLS 新闻目录、订阅、新闻稿及附件使用。未配置时沿用来源的出口选项，默认直连。显式选择直连时不使用此节点。`bls_data` 的注册查询和原有出口策略保持独立。网络对照测试仍按指定组合运行，不使用这两个节点值。
- 对照测试独立排队。每个来源只保留最近一次测试，状态为 `queued`、`running`、`done` 或 `failed`。与同一来源的采集队列共用锁。重复提交在任务执行中及完成后 30 秒内返回 `accepted=false`。worker 中断时，下一次领取会标记测试失败，避免重复发送。测试结果不参与榜单、正文、缓存、质量指标或自动修复。
- 四组按直连和代理分别测试两个客户端。每组只发一次请求，超时 10 秒，无重试，不跟随跳转。未配置代理时跳过对应两组。遇到 HTTP 401、403、429、451 或识别到验证页时，停止剩余组合。结果只记录来源主机、客户端、出口、状态、耗时、字节和解析条数等诊断字段。测试不修改正式设置。
- `scope=index` 只测首个列表请求，最多返回 5 条的计数。多步骤数据源可能需要后续请求才能产生条目。`board` 走榜单的首个请求与解析器。`homepage` 只检查指定的公开首页，无法代表专用插件成功。`unavailable` 表示不提供测试。核对实际正文时，应另行执行正式采集并查看历史。

### 从刷新到下载

下面用 Python 环境中的 httpx 演示。例子只请求两个来源，并在当前目录创建一个按快照编号命名的新文件。

```python
import os, time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import httpx

headers = {"Authorization": "Bearer " + os.environ["HOTDAY_WRITE_TOKEN"]}
with httpx.Client(base_url="http://127.0.0.1:7547/internal/v1/", headers=headers,
                  timeout=30, trust_env=False) as api:
    job = api.post("collections", json={
        "sources": ["deepmind", "tsmc_ir"], "limit": 2, "mode": "if_stale",
        "max_age_seconds": 900, "include_details": True, "priority": "high"
    }).raise_for_status().json()
    key = job["collection_id"]
    deadline = time.monotonic() + 600
    while job["status"] in {"queued", "running"}:
        if time.monotonic() > deadline:
            raise TimeoutError(key)
        time.sleep(2)
        job = api.get(f"collections/{key}").raise_for_status().json()
    print([(r["source"], r["state"], r["stats"].get("errors")) for r in job["runs"]])
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    frozen = api.post("snapshots", json={
        "name": "morning", "collection_id": key, "scope": "collection",
        "since": (now - timedelta(days=14)).isoformat(), "cutoff": now.isoformat(),
        "include_content": True, "include_tables": True,
    }).raise_for_status().json()
    identifier = frozen["id"]
    content = api.get(f"snapshots/{identifier}/export").raise_for_status().content
    if not content or len(content.splitlines()) != frozen["report"]["written"]:
        raise ValueError("Missing or incomplete snapshot")
    with Path(f"{identifier}.jsonl").open("xb") as output:
        output.write(content)
```

## 怎么判断这批数据能否使用

1. `cached` 只读缓存，未命中也不联网。`if_stale` 要求结果满足时效、条数上限和详情需求。`force` 要求刷新，同时到达的兼容任务可以共用一次抓取。同一来源只会有一个执行者。可用 `low`、`normal`、`high` 排优先级。单来源或每个订阅栏目最多取 25 个候选，完整热榜不被截短。组名为 `press_global`、`boards`、`feeds`、`board_details`。
2. 任务状态包括 `queued`、`running`、`succeeded`、`partial_success`、`failed`。即使某个来源运行成功，仍要看每条 `stats.errors`、正文数和线索数。只拿到 RSS 的情况不能计作正文。过期或失败后回退的数据标记为 `stale`，无数据时为 `missing`。历史版本的 `fetched_at` 是该版第一次保存的时间，检查抓取新鲜度请看运行完成时间。
3. 文章身份由来源、规范地址与可选的 `event_key` 组成。同一页的多次发布可以单独留存。相同正文和署名不会因榜单名次变化而新增版本。入库有逐条回滚保护。单条损坏不会撤销同批其他成功项。表格、附件和引用按来源提供的证据保留。附件通常只存元数据和原链接。
4. `scope=window` 默认选取指定来源在时间窗口内、截稿前已入库的最后版本，可使用本轮之前的资料。`scope=collection` 只取指定任务实际对应的版本，包括失败来源可用的上次成功版本。可传 `channels` 缩小栏目范围。带时区的发布时间用左闭右开区间。仅提供日期时保留来源日历日，不推测具体时刻。缺少可信日期的条目可查询，不进入日期快照。
5. 默认快照含 `article` 和 `abstract`。线索 `lead` 不进入选稿。纯数据表可通过 `/datasets` 查询，或在单独的快照中设置 `include_datasets=true`。网站普通选稿命令只接受有正文或有明确标记的论文摘要。冻结引用的是具体版本，后面的订正不会改写先前下载内容。版本与快照没有自动清理任务，应监控库容量并按实际保存策略备份。

## 本地验证

`python -m pytest -q tests/test_content*.py` 可运行离线检查。数据库集成用例要求显式传入 `HOTDAY_TEST_DSN`，必须使用临时 Unix socket、专用账号 `lab` 和库名 `storetest`，账号需可创建临时数据库。测试会创建独立随机命名的数据库并在结束时删除。请勿配置生产数据库。前端验证在 ops 目录执行类型检查、ESLint、Node 测试和 Next.js 生产构建。

## 2026 年 12 月 14 日本地验收

后续的[服务器复测记录](content-network-check.md)更新了下列首轮统计。Mistral、Meta AI、印度央行、欧洲航天局已读取正文或通告，BLS 已取得订阅线索。

在临时 PostgreSQL 实例里验证，未接入生产数据库。这里的数字是一次抽样，不代表长期可用率。

- 对照网站仓库的 `docs/press-source-backlog.csv`，8 个已有来源和 28 个新来源的建议键全部能在服务目录中找到。新增来源中，14 个读到公开正文或数据，4 个当前只取得线索，7 个受网络、拒绝访问或维护影响，3 个等待身份或授权配置。逐站证据见本页顶部的来源文档。
- 第一次联调请求 12 个来源，MLPerf 超时后调用重试接口，只重新执行了这一项。原有成功结果未被覆盖。网站从快照读回 12 条资料。
- 再从网站命令提交 7 个来源，每个最多 2 条候选。快照得到 DeepMind 1 篇、美联储 2 篇、NVIDIA 2 篇、台积电 2 篇和 UN News 2 篇。每篇台积电公告各有两张表。Qwen 的线索和 MLPerf 的独立数据集均未混入普通选稿。按编号重新导出 9 篇内容，文件逐字节一致。重复执行数据库迁移后仍可重放。指定 DeepMind 单条链接返回的正文与快照一致。
- 通过整点桥接启动 3 个真实热榜，CBC、Global News 和 SPIEGEL 分别写入 20、10、16 条。连续进行两次调度检查，只为唯一到期的来源创建一个任务。
- 运维后台完成生产构建，使用本机临时账号检查了未登录跳转、来源列表、历史版本、保存与恢复频率、立即采集和手机宽度。Compose 使用占位配置校验合并结果，未启动容器。
