# BLS、Ars、Nature 和印度快报采集核验

2026 年 12 月 14 日晚至 15 日凌晨（洛杉矶时间）在开发机执行。网络抽样不写业务库，浏览器使用新的匿名会话。以下结果不代表线上成功率。

## 12 月 15 日采集器更新

- 在开发机用注册密钥直连一次 BLS 数据 API，约 5.6 秒返回 403。本批未切换出口。保留此前成功的 `bls_data` 配置，新闻稿和 RSS 的默认出口保持直连。
- Ars 批量刷新仅请求 AI 订阅。实际通过一次直接 GET 取得 79,295 字节，20 条均有清洗后的公开摘要。全部作为 `lead` 保存，`lead_reason=rss_only`，无需逐篇请求。若明确提交单篇地址仍按原有正文规则处理。
- METI 先读取日文新闻发布页，再合并英文列表。一次仅列表任务中两个地址均返回 200，按限额保存 5 条，最新发布日期为 2026 年 12 月 15 日。本轮未请求详情。
- 两次在线采集都通过本地队列和临时 PostgreSQL 库检查了入库结果。每个来源仅测一个批次，无法推断长期成功率。

## BLS 统计数据和新闻稿分开处理

[BLS 版权说明](https://www.bls.gov/bls/linksite.htm)把机构发布的材料列入公共领域，例外包括原有版权的照片和插图。BLS 要求引用来源。网站和数据接口的网络响应仍有差异，公开属性本身无法解释特定出口为什么收到 403。

| 路径 | 实测 | 当前处理 |
|---|---|---|
| [CPI 订阅](https://www.bls.gov/feed/cpi.rss)、[就业订阅](https://www.bls.gov/feed/empsit.rss) | 本机直连均出现 403，早期服务器抽查各 12 条 | 原有 `bls` 继续按频道读取，不把摘要当成报告 |
| [就业报告](https://www.bls.gov/news.release/empsit.nr0.htm) | 本机直连、subpool 和带联系链接的客户端均出现 403 | 保留线索。单独的 PDF 样本也曾返回 403 |
| [公开数据 API](https://www.bls.gov/developers/api_signature_v2.htm) | 匿名单序列 GET 直连曾收到 403，经过 subpool 有成功样本。注册后的 worker 通过 subpool 一次 POST 取得三组数据和三份目录信息 | 独立数据源 `bls_data` 默认每天采集一次。用 `/internal/v1/datasets?sources=bls_data` 读取结果 |

### 已验证的三个序列

| 序列 | 口径 | 2026 年 11 月 | 对照 |
|---|---|---|---|
| [CUUR0000SA0](https://api.bls.gov/publicAPI/v2/timeseries/data/CUUR0000SA0) | 美国城市消费者价格指数 CPI-U，全部项目，未季调，1982–1984 年平均值为 100 | 336.040 | [FRED CPIAUCNS](https://fred.stlouisfed.org/series/CPIAUCNS) |
| [LNS14000000](https://api.bls.gov/publicAPI/v2/timeseries/data/LNS14000000) | 经季调失业率 | 4.0% | [FRED UNRATE](https://fred.stlouisfed.org/series/UNRATE) |
| [CES0000000001](https://api.bls.gov/publicAPI/v2/timeseries/data/CES0000000001) | 经季调非农就业总量，单位为千个岗位 | 159,209，标有初值 | [FRED PAYEMS](https://fred.stlouisfed.org/series/PAYEMS) |

三项最新值与 FRED 一致。非农就业序列记录岗位总量，计算新增岗位还需要比较前月，并保留前月修订。CPI-U 此处为未季调指数，不能直接当作季调环比涨幅。

三个序列各含 35 个月份。2025 年 10 月的失业率和 CPI 用横杠及说明表示缺失。保留 105 行、103 个有效数值和两处空值。检查接口成功标记、序列编号、月份、重复记录和数值格式，保留初值标记与原始精度。每组以序列网址和最新月份确定版本归属。统计月份放在 `period`，缺少发布日期时不补造日期。按发布日期过滤的快照可能不含这些数据，可直接查询数据集。

### 注册接口实测与配置

12 月 15 日在开发机用 `worker.execute` 发出一次注册查询，约 3.6 秒返回 HTTP 200，重试 0 次。三个序列都带有[需要注册密钥的目录信息](https://www.bls.gov/developers/api_signature_v2.htm)，采集统计中 `catalog_series=3`。用同一份响应在临时 PostgreSQL 库中执行队列任务，通过数据集接口读回的三张表与在线结果逐项一致，含缺数说明和初值标记。没有改动线上 worker 或业务库。

只在 worker 环境中配置 `HOTDAY_BLS_API_KEY`。有密钥时将所选序列一次提交到 `https://api.bls.gov/publicAPI/v2/timeseries/data/`，查询本年与前两个自然年。密钥随 HTTPS 请求体发送，禁止重定向。按序列编号拆分结果，保持原有的单序列链接。未配置密钥时仍按序列匿名 GET。网络诊断只做一次匿名 GET，新闻稿与 RSS 不使用密钥。

已配置 subpool 时，`bls_data` 默认选择该出口。手动选择直连时遵循设置。未配置代理时直连。默认不自动重试。注册失败、超额或访问被拒时不切换到匿名查询。接口即使返回 HTTP 200，也需校验业务状态。单个序列缺少数据时保留其余有效序列。[BLS 常见问题](https://www.bls.gov/developers/api_faqs.htm)列出未注册用户每天可查询 25 次，注册用户每天 500 次。当前剩余额度未知。

## Ars Technica AI

同一独立 Chrome 会话访问[公开 AI 订阅](https://arstechnica.com/ai/feed/)和[Gemini Agent 新闻](https://arstechnica.com/ai/2026/12/the-free-gemini-agent-begins-rolling-out-in-gemini-app-today/)。订阅 GET 返回 200，共 20 条。详情 GET 返回 405，页面标题要求确认访客为真人，正文容器和可见段落均为零。稍后查看仍为验证页，测试停在这里。

前一次相同网址的请求头对照中，直连两组均返回 405，subpool 两组均返回 200。随后两次经 subpool 的实际采集又返回 405。浏览器对照排除了该样本使用了错误 HTTP 方法的猜测。请求路径或访问时间会影响结果，证据不足以判定某个固定 IP 被封。

20 条公开订阅的正文扩展字段都包含阅读全文提示。[Ars 常见问题](https://arstechnica.com/ars-subscription-faq/)另行介绍个人全文订阅。采集器只把公开订阅当成线索。成功取得公开文章时合并广告前后的正文，明确验证页记为 `challenge`，普通 405 单独记录，不循环尝试。

## Nature 新闻和公开论文

公开文章首次访问可能发生 303。每次采集使用独立的匿名访客会话，只允许出版社的固定访客跳转并返回同一篇文章。不会读取个人浏览器数据、提交登录信息或保存跳转参数。异常跳转和登录页停止。匿名访客流程使用默认 aiohttp 客户端，手动改用 curl_cffi 时只接受直接返回的公开页面。

- `nature_news` 继续只接收新闻类型。实测最近两条都到达了文章页，都带有限制，保留线索。
- `nature_research` 从同一[官方订阅](https://www.nature.com/nature.rss)中选取研究论文。独立保留类型和版权信息，过滤更正、撤稿和附录通知。实测四篇中[一篇免费论文](https://www.nature.com/articles/s41586-026-11131-0)取得正文，三篇受限。论文不会被标成新闻。
- 两类都要求 `access=Yes`、栏目匹配且有足够的正文段落。访问墙、预览提示或明确收费标记具有优先权。不能从页眉的登录链接或孤立的免费声明推断全文权限。

## 印度快报

商业、科技两份 RSS 各有过 200 条的成功样本，本轮也遇到网络错误和超时。另一次商业订阅取得 200 条，抽查的多篇详情里，结构化数据虽然称免费，主体仍位于订阅区块。未取得可确认免费的在线正文样本。

两套采集入口都要求文章明确免费、没有订阅区块或截断提示、正文达到长度和段落要求。两个频道交替取样，一个频道超时后，另一个仍有机会取到正文。离线用例覆盖免费长文、免费声明与付费标记冲突、缺失声明和超时。未接入付费合作接口。

[印度快报 RSS 条款](https://indianexpress.com/rss/)限定个人非商业使用。商业刊物使用前，合作范围宜覆盖免费文章的采集、存储、摘要和刊发。免费阅读状态只表示普通访客能读到内容。
