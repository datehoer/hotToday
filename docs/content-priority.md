# 优先采集的 10 个来源

新增 `bls_data` 单独采集 CPI-U、失业率和非农就业总量。新闻稿仍使用 `bls`，详见[公开数据接口、单位与访问限制](public-sources-check.md)。

调用 `await collector.priority.collect("deepseek_updates", limit=3)` 返回记录和统计。传入 `url` 只处理一条，传 `include_details=False` 只做发现。常规调用使用固定的官方索引，公开链接会先经过来源路径校验，所有下载均使用 `collector.transport`。仅在来源明确提供表格或附件时才保留相应字段。发现记录的 `article_kind` 为 `lead`，正文为空，订阅简介单存到 `summary`。只有日历日期的材料使用 `article_date`。

## 入口与验证情况

2026 年 12 月 14 日在本机小样本验证。HTTP 状态只说明此次请求的结果，未测试生产环境。下列模型和硬件结果均按发布方原始口径保存。

| 来源键 | 采集内容与验证结果 |
|---|---|
| `anthropic_engineering` | [工程栏](https://www.anthropic.com/engineering)有图片先于标题的卡片。合并相同链接后读取研究或工程文章，统一使用 `original_publisher=Anthropic`。[API 迁移文章](https://www.anthropic.com/research/migrating-api-to-rust)可读，保留正文、代码块、列表、模型版本、表格与图像链接。 |
| `deepseek_updates` | [变更日志](https://api-docs.deepseek.com/updates/)按日期下每个事件拆分，单日可有多次更新。优先取站内已列出的独立公告，如 [12 月 14 日更新](https://api-docs.deepseek.com/news/news261214/)。只有日志时按日期与小节标识区分 `event_key`。保留模型名、对照版本原句、定价链接和图表。 |
| `qwen` | [研究订阅](https://qwen.ai/research/rss)可读，完整保留 `/blog?id=…` 的文章 ID。中英文订阅均只提供简介，抽样静态页只有标题，保存线索。[旧站订阅](https://qwenlm.github.io/blog/index.xml)的最新一篇是 2025 年 9 月 23 日的 [Qwen3Guard](https://qwenlm.github.io/blog/qwen3guard/)。可指定旧站单篇地址读取原文与表格，此时标记为 `archived=true`，不混入最新订阅。若公开正文包含官方模型卡，按链接提取精确 ID，保留权重、许可、上下文和评测原句。不会根据文章 ID 猜测可下载的权重。 |
| `metr` | [方法页](https://metr.org/time-horizons/)明确已停止更新。取其引用的[官方 YAML](https://metr.org/assets/benchmark_results_1_1.yaml)，v1.1 实测有 52 条模型与成功阈值组合，含置信区间。时间表示人类专家完成任务的分钟数。保留 `long_tasks_version`、任务范围、脚手架和文件摘要。网页更新时间与模型发布日期分开保存。 |
| `mlperf` | [数据中心推理页](https://mlcommons.org/benchmarks/inference-datacenter/)指向官方工作簿，v6.1 的 closed 与 open 两张工作表合计 468 条指标。工作簿下载限 4 MiB，含跳转最多等待 30 秒。仅在连接异常或超时后，尝试同一官方仓库的 GitHub Contents API，额外最多 12 秒。HTTP 拒绝时不重试。复测中直链曾超时，官方 API 可取回同轮 468 条指标。`stats.workbook_fallback` 记录通过此方式取回工作簿的次数，原超时记录保留。按提交方、系统、芯片总数、模型、场景和原始单位逐项保存。保留原表明确给出的精度档及功耗测量，不从备注推算。属于厂商提交结果。时间依据为工作簿的公开提交记录，版本与文件摘要独立保存。 |
| `tsmc_ir` | [最新公告](https://pr.tsmc.com/english/latest-news)筛选月度营收，再提取[独立公告](https://pr.tsmc.com/english/news/3361)、PDF 链接和[年度表](https://investor.tsmc.com/english/monthly-revenue/2026)。按同一月份合并，公告的十亿新台币和年度表的百万新台币各保留原值。单列环比、同比、年初至今累计。含营收原文及金额的公告作为 `article` 连同表格进入普通快照。只读到表格时为 `dataset`，无正文也无表格时只留线索。 |
| `sec_edgar` | 使用 [EDGAR submissions](https://www.sec.gov/search-filings/edgar-application-programming-interfaces) 接口。未配置真实联系身份，默认停用，未做线上申报测试。离线验证了 CIK、表单、申报编号、文件编号、报告期、提交时间、原件及附件链接、内联 XBRL 数值、单位、符号与缩放比例。 |
| `bls` | 从[官方新闻目录](https://www.bls.gov/bls/newsrels.htm)查找 CPI 和就业报告，按需读取对应目录页、正文和 PDF 链接。[CPI](https://www.bls.gov/feed/cpi.rss)和[就业订阅](https://www.bls.gov/feed/empsit.rss)补充历史记录。 |
| `ars_ai` | [AI 订阅](https://arstechnica.com/ai/feed/)提供标题、署名、摘要和时间。配置固定节点后可以在同一任务中读取公开正文，保留转载来源和附件。 |

## 配置与复测

Ars 的普通采集直连订阅，只有配置了 `HOTDAY_ARS_SUBPOOL_NODE` 并请求详情时才批量读取正文。只读列表、未配置节点或详情失败时，保留清洗后的摘要。遇到验证、拒绝或节点失效后停止本批剩余详情请求。付费文章继续只作线索。

BLS 新闻稿使用 `bls`，月度序列使用 `bls_data`。两份新闻稿 PDF 只通过单篇解析入口按需读取，不会在 RSS 或 HTML 被拒后自动下载。使用 `POST /internal/v1/articles/resolve` 并传入 `{"source":"bls","url":"https://www.bls.gov/news.release/pdf/empsit.pdf"}`，CPI 对应 `https://www.bls.gov/news.release/pdf/cpi.pdf`。只接受这两个精确的 PDF 地址，大小上限 3 MiB，子进程最多处理 64 页并校验报告标题与统计月份。缺少页面文本、发生截断或报告不匹配时记录失败。附件默认超时 90 秒，仍受来源超时覆盖及整批时间限制。实测已解析两份当期 PDF。

当期报告优先。只在名额有余时请求历史条目，按当期正文的美国东部发布日期排除对应的同名存档。带表格的新闻稿仍作为文章进入选稿池。只读列表时优先保存有发布日期的订阅链接。单篇入口不接受目录页。

SEC 仅跟踪 NVIDIA、Apple 和 Microsoft 的 10-Q、10-K、8-K 及更正文件。需要在采集服务环境中将 `HOTDAY_SEC_USER_AGENT` 配置为实际组织或应用名称、空格、真实联系邮箱，重启加载来源配置的服务后生效。采集器串行访问，每次请求后等待至少 0.2 秒，遇到 403 或 429 停止继续请求。不会将联系信息写入结果或传给第三方。

在仓库根目录运行以下命令可复测。测试使用内存中的虚构网页、RSS、JSON、YAML 与自建 XLSX，无需数据库、网络或身份配置。

```sh
python -m unittest discover -s tests -p 'test_content_priority*.py' -v
```

`stats.errors` 按阶段记录原始请求的失败原因、地址和可用状态码。未配置、找不到候选、数据格式错误、访问被拒与正文缺失分别报告。没有访问权限时不更换请求身份，也不借助第三方取得正文。

## 12 月 14 日服务器复测（洛杉矶时间）

BLS 有两种不同的访问结果。服务器上用普通 HTTP 客户端和默认的 curl_cffi 读取 CPI 与就业订阅，都收到 403。使用 curl_cffi 兼容模式并保留 HotDay 的客户端标识，两份公开订阅都返回 200，各含 12 条记录。相同配置在开发机仍返回 403。这次只给两个固定的公开订阅启用了该客户端，继续校验域名、公开 IP、实际连接地址、TLS、内容类型和大小，不使用环境代理，不跟随跳转。

这两份文件名以 `.rss` 结尾，媒体类型为 `application/rss+xml`，实际根节点却是 Atom 的 `feed`。程序按 `entry` 读取标题、公开原文地址、摘要和 `published` 时间。不会以 `updated` 代替首次发布时间。抽查的 CPI、就业报告详情均仍返回 403，订阅内容仅用于线索。首次收到详情访问拒绝后本轮停止其余详情请求，保留各条已发现的线索。

早期服务器抽查中，Ars Technica 订阅可读，详情遇到过 403。最近的固定节点和入库结果见[来源核验记录](public-sources-check.md)。
