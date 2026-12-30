# 杂志现有来源

`collector.press` 只依赖本仓库的 HTTPS 读取器和 Python 解析库。不加载网站配置，不读写数据库。调用 `await collect("bbc", limit=3)` 返回文章列表和统计。限制为每个频道 1 至 25 个不同候选，同一来源同时最多进行 2 个请求。RSS 和 Atom 只用来找标题、地址和发布时间。没有正文的条目按 `lead` 保存，arXiv 只保存论文摘要，类型为 `abstract`。

| 来源组 | 来源键 |
|---|---|
| 机构与专业网站 | openai、anthropic、deepmind、huggingface、arxiv、techcrunch、ieeespectrum、worldbank、federalreserve、eurostat、destatis、stats_cn、ons、abs_au |
| 海外订阅 | bbc、guardian、aljazeera、unnews、indianexpress、dawn、techcabal、disruptafrica、restofworld、techeu、tecnoblog、agenciabrasil、mercopress |
| 已有热榜的详情 | yna、heise、bizwatch、globalnews、ifanr、diyicaijing |

传入 `url` 时只处理该文章。没有指定地址时，热榜组从 `board` 参数取出标题、链接和名次，忽略外部传入的正文、时间和署名。传 `include_details=False` 只做发现。按日期筛选由快照层统一完成。仅有日期时保存 `article_date`，有时区的发布时间保存为 `article_published_at`，订阅时间另记为 `feed_published_at`。

订阅索引和文章使用独立的白名单。网络层检查每一跳，文章按来源匹配 HTTPS 主机和路径。原有 33 种文章地址均以路径标识文章，入库时去掉跟踪参数和片段。实际跳转时 `discovery_url` 记录入口，`hot_url` 记录最终地址。正文页有可确认的规范地址或署名机构时加 `original_url`、`original_publisher`。外部参考链接不自动访问。美联储只继续读取同日同组公告明确列出的网页版表格和实施说明。PDF 只保存地址及文件类型。

## 时间、正文与失败重试

- 巴西国家通讯社保留网页元数据 `article_published_at`、页面署名时间 `visible_published_at` 和订阅时间 `feed_published_at`。对同一篇文章，只有原始订阅条目、频道和时间均可核实，署名时间与订阅时间精确到分钟一致且订阅时间不晚于采集时，才用订阅时间写入 `content.article_version.published_at` 并计算新鲜度。未核实的记录沿用原顺序，禁止统一减三小时。
- 第一财经的单句任命消息需要同时匹配署名来源、完整决定及标题。韩联社的利率、股价与天气表按各自的表头或标题、数据行、结束标志识别。只有标题的快讯保留为线索。
- OpenAI 公开文章详情的默认响应上限为 5 MiB，订阅列表和其他来源保持原限制。
- 默认自动调度遇到连续列表故障时，Dawn 连续三次 504 后等待一小时，印度快报连续六次明确拒绝后等待六小时。等待从最后一次失败结束起计算，成功后恢复正常间隔。手动任务和自定义频率不受影响。检查来源时区分新结果、历史结果和缺失结果。

## 2026 年 12 月 14 日复测

以下是洛杉矶时间当天在本机用公共 HTTPS 入口做的少量抽样。快照 004、005 没有逐条保存失败地址，下面的结果不能用来推算历史成功率。测试不修改旧刊或生产数据库。

| 来源 | 实际结果与处理 |
|---|---|
| DeepMind | [Gemini Transcribe](https://blog.google/innovation-and-ai/models-and-research/gemini-models/gemini-transcribe-1/) 和 [Nano Banana 3](https://blog.google/innovation-and-ai/models-and-research/gemini-models/nano-banana-3/) 分别提取 12、16 段。只在 Google 的模型与研究文章路径接收这类跳转，忽略自动摘要、图注和订阅框。其他未登记路径继续拒绝。 |
| Anthropic | 排除 6 个栏目路径。12 月 2 日的[两段声明](https://www.anthropic.com/news/joint-statement-post-quantum-cryptography)按短声明收录。[产品发布页](https://www.anthropic.com/claude-opus-5-5)读取日期 2026-09-22，不补时间。 |
| 美联储 | [12 月 9 日预测公告](https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209b.htm)含 1 段、2 个附件，其中[网页附表](https://www.federalreserve.gov/monetarypolicy/fomcprojtabl20261209.htm)解析出 26 张表，保留标题、单位、行、合并单元格和脚注。另从[实施说明](https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a1.htm)识别明确的生效日期 2026-12-10。按公告路径保存 monetary、enforcement、bcreg 等原始类别。 |
| 印度快报 | [商业](https://indianexpress.com/section/business/feed/)在 22 秒和 30 秒两次尝试均超时。[科技](https://indianexpress.com/section/technology/feed/)第一次超时，第二次 HTTP 200，application/rss+xml，识别 200 条。抽样详情一篇超时，另一篇虽声明免费，正文含明确付费墙标记，只记受限线索。两个频道独立统计，不在付费墙后取正文。 |
| UN News | [RSS](https://news.un.org/feed/subscribe/en/news/all/rss.xml) 返回 HTTP 200、application/rss+xml。校验 guid 的主机和文章路径后识别 30 条。两篇普通报道在 main 的文字栏中读到 16、20 段。直播模板只保留线索。 |
| Dawn | [商业订阅](https://www.dawn.com/feeds/business)和[公开栏目](https://www.dawn.com/business)均返回 403。报告索引受限，未切换身份或绕过限制。正文模板只有离线样本通过，需在可靠取得许可的环境验证。 |
| 国家统计局 | [最新发布](https://www.stats.gov.cn/sj/zxfb/)识别 15 个链接。抽查[12 月 14 日稿件](https://www.stats.gov.cn/sj/zxfb/202612/t20261214_1966062.html)取得带时区的发布时间、正文和 2 张表。历史两条错误未复现。失败样本现在逐条记录，其他文章可继续采集。 |
| 世界银行 | 从[数据博客首页](https://blogs.worldbank.org/en/opendata)优先取 10 个最新卡片，避开历年轮播。直接重读[旧版分类文章](https://blogs.worldbank.org/en/opendata/new-world-bank-country-classifications-income-level-2020-2021)得到 2020-07-01 和 8 段，另验证了新版文章。保留数据链接。 |

## 诊断和离线复测

`stats.errors` 按条保存阶段、原因、可重试的原地址、最终主机、状态和可用的频道或内容类型。不记录重定向参数和凭证。网络失败不生成虚假文章。索引失败时 `attempted` 可为零，`missing_text` 只计算页面可达、未读到足够正文的情况。限制访问和没有日期分别统计。

运行 `python -m unittest discover -s tests -p 'test_content_press*.py'` 即可离线验证全部 33 个模板和回归场景。样本为简化的 HTML、RSS 和 Atom 结构，不带原文。
